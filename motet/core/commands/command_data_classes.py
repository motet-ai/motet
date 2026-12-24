"""
Motet - Command Data Classes

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Comprehensive command data classes for the Motet distributed framework.
    Provides standardized data structures for all distributed commands including
    model inference, tool execution, reasoning, planning, memory operations,
    and orchestration. Includes AgenticLoopData for agentic_loop pattern
    with recursive tool chaining and unified task-level streaming.

    Request context:
    - Model command payloads support `request_context` for identity/isolation/budgets that must
    travel with the request (separate from `model_settings`, which is reserved for model tuning).

Dependencies:
    - pydantic: Data validation and model definitions
    - datetime: Timestamp and time-based operations
    - typing: Type hints and annotations
    - Base command data and mixins
    - Command data registry

Usage:
    from motet.core.commands.command_data_classes import (
        ModelInferenceData, ToolExecutionData, AgentTurnData
    )
    
    # Create model inference data
    data = ModelInferenceData(
        messages=[Message(role="user", content="Hello")],
        model_settings={
            "provider": "openai",
            "model_name": "gpt-6-luna",
            "temperature": 0.7,
            "max_tokens": 1000
        }
    )
    
    # Create tool execution data
    tool_data = ToolExecutionData(
        tool_name="web_search",
        parameters={"query": "AI news"}
    )

Notes:
    - Provides standardized data structures for all command types
    - Includes automatic Message serialization and deserialization
    - Supports model inference, streaming, and embedding operations
    - Includes tool execution, discovery, and listing operations
    - Supports reasoning, planning, and memory operations
    - Integrates with command data registry for centralized management
    - Includes comprehensive validation and error handling
"""


from typing import Dict, Any, Optional, List, Union, Literal
from enum import Enum
from datetime import datetime, timezone
from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator
from motet.core.commands.base_command_data import (
    BaseCommandData,
    MessageFieldMixin,
    unknown_command_data_keys,
)
from motet.core.commands.command_data_registry import command_data_registry
from motet.core.artifacts.preparation import ArtifactPrepHints
from motet.core.types import CanonicalToolSchema, FactKind, FactSource, OutputContract, RequestContext, SkillRef


# Import enum for tool discovery
from motet.core.oversight.oversight_agent import OVERSIGHT_AGENT_KEY
from motet.core.tools.distributed_discovery import ToolDiscoveryContext


# Identity / model / schedule inheritance keys. Copied onto the runtime stack
# in tool_execution and into schedule_context so schedule_command / agent_turn
# see agent, surface, roles, and model settings (ADR-0083).
SCHEDULE_CONTEXT_KEYS: tuple = (
    "agent_id",
    "conversation_primary_agent_id",
    "surface_id",
    "principal_roles",
    "role",
    "enable_thinking",
    "reasoning_effort",
    "model_profile_name",
    "model_provider",
    "model_name",
    # Propagate API/gateway memory policy so workers honor caller Config
    # (e.g. MOTET_MEMORY_AGENT_SCOPE_MODE) instead of only worker boot env.
    "memory_agent_scope_mode",
    "memory_tools_starting",
)

# Agent ToolFilter snapshot for meta-tools (core.tools_search / core.tool_call).
# Must reach nested tool_execution metadata so generic dispatch and disclosure
# enforce the same exclude/prefix/category/no_workflows gates that shaped the
# shortlist (ADR-0128 meta-tool progressive disclosure).
TOOL_FILTER_CONTEXT_KEYS: tuple = ("tool_filter_metadata",)

# Everything that must survive into child distributed_context.metadata when
# spawning tool_execution / nested agent turns. Use this (not SCHEDULE alone)
# anywhere that rebuilds a metadata dict for motet.join/do/gather — explicit
# metadata= replaces parent metadata rather than merging.
HANDOFF_CONTEXT_KEYS: tuple = (
    "handoff_depth",
    "handoff_path",
    "handoffs",
)

# ``approvals_unavailable``: a caller that cannot show a turn waiting for approval (the
# OpenAI-compatible API); a call needing approval is refused instead of suspending the turn.
# ``OVERSIGHT_AGENT_KEY``: the agent whose oversight settings apply, written by core.agent_turn
# and inherited by every command the turn starts (``motet.core.oversight.oversight_agent``).
OVERSIGHT_CONTEXT_KEYS: tuple = ("approvals_unavailable", OVERSIGHT_AGENT_KEY)

#: Who asked the turn (``core.ask_agent``) and which conversations the person mentioned: Motet writes both.
ASK_CONTEXT_KEYS: tuple = ("asked_by", "mentions")
DELEGATED_CONTEXT_KEYS: tuple = (
    SCHEDULE_CONTEXT_KEYS
    + ASK_CONTEXT_KEYS
    + TOOL_FILTER_CONTEXT_KEYS
    + HANDOFF_CONTEXT_KEYS
    + OVERSIGHT_CONTEXT_KEYS
)


# ========================================
# Utility Functions for Serialization
# ========================================
# Note: Message deserialization is now handled automatically by:
# - BaseCommandData for 'conversation_history' field
# - MessageFieldMixin for 'messages' field
# No utility functions needed for most cases!


# Model Commands
class ModelInferenceData(MessageFieldMixin, BaseCommandData):
    """
    Data payload for model inference operations.
    
    For API-based inference:
        model_settings = {
            "provider": "openai",  # or "anthropic", "google"
            "model_name": "gpt-4",
            "temperature": 0.7,  # Optional, defaults to 0.2
            "max_tokens": 1000  # Optional, defaults to 8000
        }
    
    For native function calling:
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Get weather for a location",
                    "parameters": {...}
                }
            }
        ]
    """
    messages: List[Any] = Field(
        default_factory=list,
        description="Conversation messages for the model. Each item should be {role, content} (Message-like dict/object).",
    )
    model_settings: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Model configuration (e.g., provider, model_name, temperature, max_tokens).",
    )
    request_context: Optional[RequestContext] = Field(
        default=None,
        description="Request-scoped context (identity/isolation/budgets; see motet.core.types.RequestContext)",
    )
    stream: bool = Field(
        default=False,
        description="If True, stream tokens/events rather than returning a single final response.",
    )
    tools: Optional[List[Union[Dict[str, Any], CanonicalToolSchema]]] = Field(
        default=None,
        description="Optional tool schemas for native function calling. Accepts CanonicalToolSchema objects or their dict form.",
    )
    skill_refs: Optional[List[SkillRef]] = Field(
        default=None,
        description="Skills applied for this inference call (observability only; adapters do not reinterpret).",
    )
    output_contract: Optional[OutputContract] = Field(
        default=None,
        description="Canonical structured-output contract (e.g. Json_schema for grammar-constrained decoding). Adapters that support it constrain generation; others degrade to unconstrained output.",
    )

    @field_validator("request_context", mode="before")
    @classmethod
    def _coerce_request_context(cls, v: Any) -> Optional[RequestContext]:
        """Accept a dict (a deserialized payload) as RequestContext."""
        if v is None:
            return None
        if isinstance(v, RequestContext):
            return v
        if isinstance(v, dict):
            return RequestContext(**v)
        raise ValueError(f"request_context must be RequestContext or dict, got {type(v).__name__}")

    @field_validator("output_contract", mode="before")
    @classmethod
    def _coerce_output_contract(cls, v: Any) -> Optional[OutputContract]:
        """Accept a dict (a deserialized payload) as OutputContract."""
        if v is None:
            return None
        if isinstance(v, OutputContract):
            return v
        if isinstance(v, dict):
            return OutputContract(**v)
        raise ValueError(f"output_contract must be OutputContract or dict, got {type(v).__name__}")

    @field_validator("skill_refs", mode="before")
    @classmethod
    def _coerce_skill_refs(cls, v: Any) -> Optional[List[SkillRef]]:
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError("skill_refs must be a list or None")
        out: List[SkillRef] = []
        for item in v:
            if isinstance(item, SkillRef):
                out.append(item)
            elif isinstance(item, dict):
                out.append(SkillRef(**item))
            else:
                raise ValueError(f"skill_refs items must be SkillRef or dict, got {type(item).__name__}")
        return out


class ModelStreamData(MessageFieldMixin, BaseCommandData):
    """Data payload for model streaming operations."""
    messages: List[Any] = Field(
        default_factory=list,
        description="Conversation messages for the model. Each item should be {role, content} (Message-like dict/object).",
    )
    stream_key: str = Field(
        default="",
        description="Redis stream key to write streaming tokens/events to.",
    )
    new_paragraph: bool = Field(
        default=False,
        description=(
            "The reply on this stream already shows text: put a blank line before this call's first text. "
            "Only the streamed tokens carry it; final_content does not."
        ),
    )
    tools: Optional[List[Union[Dict[str, Any], CanonicalToolSchema]]] = Field(
        default=None,
        description="Optional tool schemas for native function calling. Accepts CanonicalToolSchema objects or their dict form.",
    )
    model_settings: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Model configuration (e.g., provider, model_name, temperature, max_tokens).",
    )
    request_context: Optional[RequestContext] = Field(
        default=None,
        description="Request-scoped context (identity/isolation/budgets; see motet.core.types.RequestContext)",
    )
    skill_refs: Optional[List[SkillRef]] = Field(
        default=None,
        description="Skills applied for this streaming call (observability only; adapters do not reinterpret).",
    )
    output_contract: Optional[OutputContract] = Field(
        default=None,
        description="Canonical structured-output contract (e.g. Json_schema for grammar-constrained decoding). Adapters that support it constrain generation; others degrade to unconstrained output.",
    )

    @field_validator("request_context", mode="before")
    @classmethod
    def _coerce_request_context(cls, v: Any) -> Optional[RequestContext]:
        """Accept a dict (a deserialized payload) as RequestContext."""
        if v is None:
            return None
        if isinstance(v, RequestContext):
            return v
        if isinstance(v, dict):
            return RequestContext(**v)
        raise ValueError(f"request_context must be RequestContext or dict, got {type(v).__name__}")

    @field_validator("output_contract", mode="before")
    @classmethod
    def _coerce_output_contract_stream(cls, v: Any) -> Optional[OutputContract]:
        """Accept a dict (a deserialized payload) as OutputContract."""
        if v is None:
            return None
        if isinstance(v, OutputContract):
            return v
        if isinstance(v, dict):
            return OutputContract(**v)
        raise ValueError(f"output_contract must be OutputContract or dict, got {type(v).__name__}")

    @field_validator("skill_refs", mode="before")
    @classmethod
    def _coerce_skill_refs_stream(cls, v: Any) -> Optional[List[SkillRef]]:
        if v is None:
            return None
        if not isinstance(v, list):
            raise ValueError("skill_refs must be a list or None")
        out: List[SkillRef] = []
        for item in v:
            if isinstance(item, SkillRef):
                out.append(item)
            elif isinstance(item, dict):
                out.append(SkillRef(**item))
            else:
                raise ValueError(f"skill_refs items must be SkillRef or dict, got {type(item).__name__}")
        return out


class EmbeddingData(BaseCommandData):
    """Data payload for embedding operations."""
    texts: List[str] = Field(
        default_factory=list,
        description="List of input texts to embed.",
    )
    model: Optional[str] = Field(
        default=None,
        description="Optional embedding model identifier (provider-specific).",
    )


class ImageGenerationData(BaseCommandData):
    """
    Data payload for image generation operations.

    Generated images are stored as artifacts (ArtifactKind.GENERATED_IMAGE) and returned
    as canonical artifact-backed MediaParts so they reuse derivations, retention, RAG, and
    the multimodal-input path.
    """
    prompt: str = Field(
        default="",
        description="Text prompt describing the image(s) to generate.",
    )
    model_settings: Dict[str, Any] = Field(
        default_factory=dict,
        description="Provider/model settings (provider, model_name, response_format, etc.).",
    )
    n: int = Field(
        default=1,
        ge=1,
        le=10,
        description="Number of images to generate.",
    )
    size: Optional[str] = Field(
        default=None,
        description="Requested size as WIDTHxHEIGHT or 'auto' (provider-dependent).",
    )
    quality: Optional[str] = Field(
        default=None,
        description="Rendering quality: 'low', 'medium', 'high' or 'auto' on every image model; gpt-image-2.6 also takes 'xhigh' and 'max'. Each step up costs more. A request that names none is drawn at 'medium'.",
    )
    complexity: Optional[str] = Field(
        default=None,
        description="How much the model plans the image before drawing it ('low', 'medium' or 'high'), where the model supports it.",
    )
    background: Optional[str] = Field(
        default=None,
        description="Provider-specific background hint (e.g. 'transparent').",
    )
    input_image_artifact_ids: Optional[List[str]] = Field(
        default=None,
        description=(
            "Source image artifact IDs to edit. With any, the model redraws them following the prompt "
            "(restyle, extend, combine); without, it draws from the prompt alone."
        ),
    )
    trigger_derivations: bool = Field(
        default=True,
        description="If True, dispatch image derivations (thumb/base/detail) for each generated image.",
    )
    filename: Optional[str] = Field(
        default=None,
        description="Optional base filename to attach to stored generated images.",
    )
    ttl_seconds: Optional[int] = Field(
        default=None,
        description="Optional TTL (seconds) for stored generated-image artifacts.",
    )
    request_context: Optional[RequestContext] = Field(
        default=None,
        description="Request-scoped identity/isolation/budgets.",
    )


# Tool Commands
class ToolExecutionData(BaseCommandData):
    """Data payload for tool execution operations."""
    tool_name: str = Field(
        default="",
        description="Registered tool name to execute (e.g., 'core.web_search', 'core.schedule_command').",
    )
    parameters: Dict[str, Any] = Field(
        default_factory=dict,
        description="Tool parameters object to pass to the tool (must match the tool schema).",
    )
    tool_call_id: Optional[str] = Field(
        default=None,
        description="Optional upstream tool call identifier for traceability (e.g., OpenAI tool_call id).",
    )
    # Batching metadata for multi-tool-call assistant messages (ADR-0061)
    tool_call_group_id: Optional[str] = Field(
        default=None,
        description="Optional batch/group ID for grouped tool calls from the same assistant message.",
    )
    tool_call_index: Optional[int] = Field(
        default=None,
        description="Optional index of this tool call within the group (0..N-1).",
    )
    # Stream key for tool execution events (for real-time UI updates)
    stream_key: Optional[str] = Field(
        default=None,
        description="Optional Redis stream key for streaming tool execution events to the frontend.",
    )
    background: bool = Field(
        default=False,
        description="True when the agent does not wait for the call: its row says so until the result comes.",
    )
    # conversation_history inherited from BaseCommandData with automatic Message conversion


class ToolListData(BaseCommandData):
    """Data payload for tool listing operations."""
    include_mcp_tools: bool = Field(
        default=True,
        description="If True, include MCP-provided tools in the listing.",
    )
    include_builtin_tools: bool = Field(
        default=True,
        description="If True, include built-in (native) tools in the listing.",
    )


class LoopSampleData(BaseCommandData):
    """Data payload for sampling the event loop of the seat a command is pinned to."""
    seconds: float = Field(
        default=10.0,
        ge=0.5,
        le=30.0,
        description="How long to sample the loop, in seconds (0.5 to 30). The loop keeps running other commands meanwhile.",
        json_schema_extra={"example": 10.0},
    )
    top: int = Field(
        default=15,
        ge=1,
        le=50,
        description="How many of the busiest Motet code lines to return.",
        json_schema_extra={"example": 15},
    )
    connections: bool = Field(
        default=False,
        description="Also count the Valkey connections the process opens and closes in the window, by the Motet code line that opened or closed each.",
        json_schema_extra={"example": False},
    )
    commands: bool = Field(
        default=False,
        description="Also count the Valkey round trips the process makes in the window, with their commands, peers and reply waits, by the Motet code line that sent each.",
        json_schema_extra={"example": False},
    )
    profile: bool = Field(
        default=False,
        description="Also report the CPU every thread of the seat's process used in the window, charged to the code it was running: by thread, innermost function, package, Motet function and stack.",
        json_schema_extra={"example": False},
    )


class ToolDiscoveryData(BaseCommandData):
    """Data payload for tool discovery operations."""
    content: str = Field(
        default="",
        description="Text content to analyze for tool discovery (the user request or relevant context).",
    )
    context_type: ToolDiscoveryContext = Field(
        default=ToolDiscoveryContext.USER_PROMPT,
        description="Context type for discovery (e.g., user_prompt, system_prompt).",
    )
    max_tools: int = Field(
        default=3,
        description="Maximum number of tool candidates to return.",
    )
    # conversation_history inherited from BaseCommandData with automatic Message conversion
    reasoning_task_data: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional reasoning task data to condition discovery on (free-form).",
    )
    discovery_type: str = Field(
        default="all",
        description="Discovery mode: 'all', 'available', or 'capabilities'.",
    )
    filter_criteria: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional structured filters for discovery (free-form key/value).",
    )
    
    def model_dump(self, **kwargs):
        """Custom model dump to ensure enum serialization."""
        data = super().model_dump(**kwargs)
        # Ensure context_type is serialized as string value
        if 'context_type' in data and hasattr(data['context_type'], 'value'):
            data['context_type'] = data['context_type'].value
        return data


class AgentListData(BaseCommandData):
    """Data payload for agent listing operations."""
    principal_roles: List[str] = Field(
        default_factory=list,
        description="Principal roles used to filter visible agents. Empty means no role filter.",
    )


# Memory Commands
class MemoryStoreData(BaseCommandData):
    """Data payload for memory storage operations."""
    content: str = Field(
        default="",
        description="Content to store in memory (plain text).",
    )
    type: str = Field(default="note", description="Memory type (e.g., 'fact', 'conversation_transcript', 'tool_invocation')")
    metadata: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Optional metadata associated with the memory item (free-form key/value), sealed with it.",
    )
    scope_type: Optional[str] = Field(
        default=None,
        description=(
            "Memory scope: 'principal', 'conversation', or 'task'. Omit for the default: "
            "'principal' when long_term is true, 'conversation' otherwise. "
            "A principal row is not tied to the conversation it was stored in. 'global' (a project fact) is "
            "refused: an admin writes project facts in Manage, a bundle through motet.memory."
        ),
    )
    long_term: Optional[bool] = Field(
        default=None,
        description=(
            "If True, the memory item is indexed into the LTM vector store for "
            "semantic recall. If None, determined by memory type ('summary' "
            "indexes). Conversation episodes ('assistant_response', "
            "'conversation_transcript', 'tool_invocation', 'user_message') are "
            "never indexed; long_term=True on one is an error."
        ),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        description=(
            "Optional conversation to file this item under. Use when a parent "
            "command writes a spawn-child transcript. Metadata conversation_id "
            "is ignored; this field is the trusted override and is honored "
            "only for the current conversation or a recorded child of it."
        ),
    )
    source: Optional[FactSource] = Field(
        default=None,
        description=(
            "For a fact (a 'principal' or 'global' row): where it came from. "
            "'user_stated' when the person said it or asked to remember it, "
            "'user_confirmed' when they confirmed it, 'inferred' (the default) "
            "when the agent or code concluded it, 'tool_result' when it was read "
            "from a tool. Only stated and confirmed facts are injected as true. "
            "'admin' is written only by an organization admin in Manage and is refused here."
        ),
        json_schema_extra={"example": "user_stated"},
    )
    kind: Optional[FactKind] = Field(
        default=None,
        description=(
            "For a fact: preference, profile, instruction, plan, event or knowledge. "
            "Omitted, it follows type ('user_preference' is a preference), else knowledge."
        ),
        json_schema_extra={"example": "profile"},
    )
    subject: Optional[str] = Field(
        default=None,
        description=(
            "For a fact: what it is about, as a short phrase ('home city', 'job'). "
            "A current fact of the same owner with the same subject is superseded "
            "by this one (kept, with valid_to and superseded_by), never deleted."
        ),
        json_schema_extra={"example": "home city"},
    )
    entities: Optional[List[str]] = Field(
        default=None,
        description="For a fact: names it mentions (people, places, products), normalized to lower case.",
        json_schema_extra={"example": ["lisbon"]},
    )
    confidence: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="For a fact: how sure the writer is, 0 to 1. Omitted: 1.0 for stated or confirmed, 0.6 for inferred.",
    )
    pinned: Optional[bool] = Field(
        default=None,
        description=(
            "For a fact: inject it into every turn (within the pinned budget). True only when the person asked "
            "for it to be kept in mind always (an explicit pin, injected before automatic ones). Omitted: a "
            "safety_critical fact, or a stated or confirmed profile fact, is pinned."
        ),
    )
    safety_critical: Optional[bool] = Field(
        default=None,
        description=(
            "For a fact: an allergy, or a dietary restriction kept for a health or religious reason. It is "
            "pinned (unless pinned is false) and injected before other pinned facts."
        ),
    )
    evidence_span: Optional[str] = Field(
        default=None,
        description="For a fact: the person's words it was taken from, quoted (at most 500 characters kept).",
    )

    @field_validator("source")
    @classmethod
    def _no_admin_source(cls, value: Optional[FactSource]) -> Optional[FactSource]:
        if value == FactSource.ADMIN:
            raise ValueError("source 'admin' is written only by the memories API for an organization admin")
        return value


class MemoryVectorIndexData(BaseCommandData):
    """Data payload for async LTM vector indexing after KV write."""

    memory_id: str = Field(
        ...,
        description="Memory item id to load from the KV store and upsert into the vector index.",
    )


class MemoryExtractData(BaseCommandData):
    """One finished turn for background fact extraction (dispatched by ``core.finalize_turn``)."""

    user_texts: List[str] = Field(
        default_factory=list,
        description="The person's message(s) of the turn: the only words read as claims.",
    )
    context: Optional[str] = Field(
        default=None,
        description="The agent's previous message, to understand what the person answered; never a source of facts.",
    )
    tool_evidence: List[Dict[str, str]] = Field(
        default_factory=list,
        description="Tool results of the turn as evidence ({tool, result}); a fact taken from one is inferred.",
    )
    turn_id: str = Field(default="", description="The turn's task id: evidence, and the seed of stable fact ids.")
    agent_id: Optional[str] = Field(default=None, description="Qualified id of the agent that ran the turn.")


class MemoryAfterTurnData(BaseCommandData):
    """A finished root turn's memory work, handed off by ``core.finalize_turn``."""

    user_texts: List[str] = Field(default_factory=list, description="The person's message(s) of the turn.")
    context: Optional[str] = Field(default=None, description="The agent's previous message (never a source of facts).")
    tool_evidence: List[Dict[str, str]] = Field(default_factory=list, description="The turn's successful tool results.")
    tools_called: List[str] = Field(default_factory=list, description="Every tool the turn called, by name.")
    assistant_response: str = Field(default="", description="The agent's reply that ended the turn.")
    turn_id: str = Field(default="", description="The turn's task id.")
    agent_id: Optional[str] = Field(default=None, description="Qualified id of the agent that ran the turn.")
    at: Optional[float] = Field(default=None, description="When the turn ended (epoch seconds).")


class MemoryIndexExchangeData(BaseCommandData):
    """One finished turn's exchange to index for conversation search (dispatched by ``core.finalize_turn``)."""

    user_texts: List[str] = Field(default_factory=list, description="The person's message(s) of the turn.")
    agent_text: str = Field(default="", description="The agent's reply that ended the turn.")
    turn_id: str = Field(default="", description="The turn's task id: the exchange row's id is derived from it.")
    at: Optional[float] = Field(default=None, description="When the turn ended (epoch seconds); omitted, now.")
    agent_id: Optional[str] = Field(default=None, description="Qualified id of the agent that ran the turn.")


class ConversationSearchData(BaseCommandData):
    """A search over the caller's own conversations in this project."""

    query: str = Field(..., min_length=1, description=(
        "What to find, in natural language; date phrases ('last week', 'in August', 'before I moved') "
        "filter by when it was said."), json_schema_extra={"example": "what did we decide about the boat last week?"})
    limit: int = Field(default=5, ge=1, le=20, description="Maximum passages to return.")
    since: Optional[datetime] = Field(default=None, description=(
        "Only what was said at or after this time (ISO 8601; UTC when no offset). With since or until set, "
        "date phrases in the query are searched as words."), json_schema_extra={"example": "2026-08-01T00:00:00Z"})
    until: Optional[datetime] = Field(default=None, description=(
        "Only what was said before this time (ISO 8601; UTC when no offset)."),
        json_schema_extra={"example": "2026-09-01T00:00:00Z"})
    include_current: bool = Field(default=False, description=(
        "Also search the conversation the call is made from, for its earlier turns left out of the context (left "
        "out by default: its recent turns are in context)."))
    include_older: bool = Field(default=False, description=(
        "Also run the detailed search over the caller's shelved conversations (no turn for 30 days): every older "
        "exchange is compared with the query, which takes a few seconds. It runs on its own when nothing else "
        "matches; the result's older block says whether it ran or was refused (one at a time per person)."))
    conversation_id: Optional[str] = Field(default=None, max_length=200, description=(
        "Search only this conversation of the caller's in this project: its best exchanges come back with the "
        "text of both sides, in the order they were said."))


class MemorySummarizeData(BaseCommandData):
    """A quiet conversation to summarize (or whose summary to refresh)."""

    conversation_id: str = Field(..., description="The conversation to summarize.")
    agent_id: Optional[str] = Field(default=None, description="Qualified id of the conversation's agent.")


class MemoryForgetData(BaseCommandData):
    """Data payload for targeted memory deletion (KV + vector)."""

    memory_ids: Optional[List[str]] = Field(
        default=None,
        description="Memory IDs to delete. Required unless description or subject is set.",
    )
    description: Optional[str] = Field(
        default=None,
        description=(
            "Forget the caller's own long-term facts in this tenant and project "
            "that match this text by meaning (e.g. 'my favourite fruit is the "
            "persimmon'). Use without memory_ids. "
            "The result lists what was forgotten under 'forgotten', or, when nothing "
            "matched, the closest current facts under 'candidates'."
        ),
    )
    subject: Optional[str] = Field(
        default=None,
        description=(
            "Forget the caller's current facts about this subject (e.g. 'home city') "
            "and the facts they replaced: the same stored subject, or one whose words "
            "contain these (or the reverse) when that names one subject. Combines with "
            "description; when the description matches one value of the subject, the "
            "subject's other current facts stay."
        ),
    )
class MemoryRecallData(BaseCommandData):
    """Recall of the caller's facts and the project's facts."""
    query: str = Field(
        default="",
        description=(
            "What to recall, in natural language; facts are found by meaning and keyword coverage. "
            "Empty: the newest facts."
        ),
    )
    limit: int = Field(
        default=10,
        description="Maximum number of facts to return.",
    )
    include_superseded: bool = Field(
        default=False,
        description=(
            "Also return facts a newer fact replaced, each with its status, for questions about the past "
            "('where did I live before?'). The turn's automatic recall never injects them."
        ),
    )


# Conversation commands (ADR-0072, ADR-0083)
class ListConversationsData(BaseCommandData):
    """Data payload for listing conversations (tenant/principal from motet context), with agent/surface scoping."""
    limit: int = Field(default=100, description="Maximum number of conversations to return.")
    agent_id: Optional[str] = Field(
        default=None,
        description="Filter by agent (e.g. core.default). Omitted defaults to core.default.",
    )
    surface_id: Optional[str] = Field(
        default=None,
        description="Filter by surface (e.g. demo_chat, ops_dashboard). Omitted returns all surfaces for agent.",
    )


class GetConversationData(BaseCommandData):
    """Data payload for getting one conversation's details and a page of its history, newest page first."""
    conversation_id: str = Field(..., description="Conversation ID to fetch.")
    cursor: Optional[str] = Field(
        default=None,
        description="The next_cursor of the page read before, for the turns before it; omit for the newest page.",
    )
    page_size: int = Field(default=50, ge=1, le=200, description="Turns on the page (1 to 200).")


class ClearConversationData(BaseCommandData):
    """Data payload for clearing a conversation (registry + memory/vector)."""
    conversation_id: str = Field(
        ...,
        description=(
            "Conversation ID to clear. Isolated descendants of this conversation "
            "(spawn children and workflow conversation_scope children) are cleared too."
        ),
    )
    delete_files: bool = Field(
        default=False,
        description=(
            "Also delete the files the conversations made (screenshots, generated images, files tools wrote). "
            "Without it they stay with the person's files; the turns' stored tool data is deleted either way."
        ),
    )


class StartConversationData(BaseCommandData):
    """Data payload for creating a conversation from another one, on the person's click on its card."""
    conversation_id: str = Field(..., description="The conversation the card is in.")
    offer_id: str = Field(..., min_length=1, max_length=64,
                          description="The card's offer_id; one card creates one conversation.")
    title: str = Field(default="", max_length=200, description="The new conversation's title.")
    brief: str = Field(
        default="", max_length=8000,
        description="For mode discuss: the brief written as the new conversation's first message.",
    )
    mode: Literal["discuss", "do"] = Field(
        default="discuss",
        description="discuss writes the brief and runs nothing; do writes nothing, the caller sends the brief as a message.",
    )


class RegisterConversationData(BaseCommandData):
    """Data payload for registering or touching a conversation in the registry. Scope is set on create only."""
    conversation_id: str = Field(..., description="Conversation ID to register or touch.")
    title: Optional[str] = Field(default=None, description="Optional display title.")
    agent_id: Optional[str] = Field(
        default=None,
        description="Agent that owns this conversation (e.g. core.default). Set on create only.",
    )
    surface_id: Optional[str] = Field(
        default=None,
        description="Surface/channel where conversation occurred (e.g. demo_chat, ops_dashboard). Set on create only.",
    )


class UpdateConversationTitleData(BaseCommandData):
    """Data payload for updating a conversation's display title (rename)."""
    conversation_id: str = Field(..., description="Conversation ID to rename.")
    title: str = Field(..., description="New display title.")


class WorkerLifecycleAction(str, Enum):
    """Supported worker lifecycle actions."""

    START = "start"
    STOP = "stop"
    RESTART = "restart"


class WorkerLifecycleData(BaseCommandData):
    """Data payload for worker lifecycle actions."""

    worker_id: str = Field(
        ...,
        description="Target worker ID (e.g., core_worker1).",
        json_schema_extra={"example": "core_worker1"},
    )
    action: WorkerLifecycleAction = Field(
        ...,
        description="Lifecycle action to perform.",
        json_schema_extra={"example": "restart"},
    )
    timeout_seconds: int = Field(
        default=30,
        description="Timeout in seconds for stop operations.",
        json_schema_extra={"example": 30},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID or service account requesting the action.",
        json_schema_extra={"example": "admin-user"},
    )


class ProvisionTenantData(BaseCommandData):
    """Data payload for provisioning a tenant compute domain."""

    tenant_id: str = Field(
        ...,
        description="Tenant catalog id (lowercase slug, 1-63 chars).",
        json_schema_extra={"example": "acme"},
    )
    tier: str = Field(
        default="standard",
        description="Capacity tier recorded on the domain (drives worker count and slot defaults).",
        json_schema_extra={"example": "standard"},
    )
    desired_workers: int = Field(
        default=1,
        description="Number of dedicated workers this tenant's pool should run.",
        json_schema_extra={"example": 1},
    )
    slots_per_worker: int = Field(
        default=100,
        description="Concurrency slots each tenant worker advertises.",
        json_schema_extra={"example": 100},
    )
    requests_per_minute: int = Field(
        default=0,
        description="Tenant-aggregate API request budget per minute; 0 means no tenant-level cap.",
        json_schema_extra={"example": 600},
    )
    media_seats: int = Field(
        default=1,
        ge=1,
        description="How many media seats (video derivation, the core.media component) the tenant runs when media work arrives.",
        json_schema_extra={"example": 1},
    )
    idle_ttl_seconds: int = Field(
        default=0,
        description=(
            "Seconds the tenant's seats may sit with no command in flight before "
            "the lifecycle worker releases them (0 = platform default "
            "MOTET_TENANT_IDLE_TTL_SECONDS; negative = never, always warm)."
        ),
        json_schema_extra={"example": 1800},
    )
    audit_retention_days: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "Days the tenant's command audit rows are kept (0 = platform default "
            "MOTET_AUDIT_RETENTION_DAYS, 365). Held between 30 days and the operator "
            "maximum MOTET_AUDIT_RETENTION_MAX_DAYS (730). Omitted keeps the tenant's current setting."
        ),
        json_schema_extra={"example": 365},
    )
    seat_log_retention_days: int = Field(
        default=0,
        ge=0,
        description=(
            "Days the tenant's seat logs are kept (0 = platform default "
            "MOTET_SEAT_LOG_RETENTION_DAYS, 14). Held between 3 and 90 days."
        ),
        json_schema_extra={"example": 14},
    )
    user_grant_mode: Optional[str] = Field(
        default=None,
        description=(
            "User grants for this tenant: off, log or enforce; empty for the platform "
            "default MOTET_USER_GRANT_MODE. Omitted keeps the tenant's current mode."
        ),
        json_schema_extra={"example": "log"},
    )
    workspace_storage_gib: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "GiB the tenant's kept workspaces may use, its plan (0 = platform default "
            "MOTET_WORKSPACE_STORAGE_GIB, 20). Omitted keeps the tenant's current plan."
        ),
        json_schema_extra={"example": 20},
    )
    valkey_keep_awake: Optional[bool] = Field(
        default=None,
        description=(
            "Keep the tenant's own Valkey awake however quiet the tenant is (its seats still start on demand). "
            "Off by default; omitted keeps the tenant's current setting."
        ),
        json_schema_extra={"example": True},
    )
    max_size_class: Optional[str] = Field(
        default=None,
        description=(
            "The largest size class the tenant may choose for a package's seats: small, medium, large or xlarge; "
            "empty for its tier's (MOTET_PLAN_MAX_SIZE_CLASS). Omitted keeps the tenant's current cap."
        ),
        json_schema_extra={"example": "large"},
    )
    max_package_seats: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The most seats the tenant may run one package on; 0 for its tier's (MOTET_PLAN_MAX_PACKAGE_SEATS). "
            "Omitted keeps the tenant's current cap."
        ),
        json_schema_extra={"example": 4},
    )
    seat_budget_gib: Optional[int] = Field(
        default=None,
        ge=0,
        description=(
            "The class memory the tenant's running seats may hold at once, in GiB; 0 for its tier's "
            "(MOTET_SEAT_BUDGET_GIB_BY_TIER, 16 by default). Omitted keeps the tenant's current budget."
        ),
        json_schema_extra={"example": 16},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID or service account requesting the provision.",
        json_schema_extra={"example": "admin-user"},
    )


class ClaimTenantWorkerData(BaseCommandData):
    """Data payload for claiming a blank checkout-pool worker for a tenant."""

    tenant_id: str = Field(
        ...,
        description="Tenant to claim this worker for. The worker must currently be a blank checkout-pool worker.",
        json_schema_extra={"example": "acme"},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID or service account requesting the claim.",
        json_schema_extra={"example": "lifecycle-manager"},
    )


class AnnounceMcpToolsChangedData(BaseCommandData):
    """Tell an organization's running workers to register one installed MCP server's tools again."""

    tenant_id: str = Field(..., description="The organization whose workers are told",
                           json_schema_extra={"example": "acme"})
    service_id: str = Field(..., description="The installed MCP server whose tool view changed",
                            json_schema_extra={"example": "weather"})


class EnsureMcpServerSeatData(BaseCommandData):
    """Wake or claim the MCP server seat that serves one MCP instance."""

    service_id: str = Field(..., description="MCP server id (its mcp bundle's name), e.g. playwright")
    instance_key: str = Field(..., description="MCP instance key the seat serves")
    tenant_id: str = Field(..., description="Tenant the instance belongs to")
    bundle_publisher: str = Field(
        ...,
        min_length=1,
        description=(
            "The registry that published the server's mcp bundle version. The seat runs that version's "
            "pinned image from its own disk; the tenant must have the version installed or have published it."
        ),
        json_schema_extra={"example": "platform"},
    )
    warm: bool = Field(
        default=True,
        description=(
            "The service's x-seat warm setting, recorded on the seat: a release (core.release_seat, the idle "
            "sweep) keeps the seat's memory only when this is true."
        ),
        json_schema_extra={"example": True},
    )
    bundle_version: str = Field(
        ...,
        min_length=1,
        description="The server's mcp bundle version (the bundle is service_id).",
        json_schema_extra={"example": "2651d384998ed11ee3e4a945798f1514bba004a3cb355b22dd9b4d40edc96104"},
    )
    entry_revision: str = Field(
        default="",
        description=(
            "The revision of the caller's lockbox entry that the server is started with, for a server that "
            "acts as a person; empty for any other. Recorded on the seat, so the platform's idle pass can "
            "discard a seat whose token was replaced since. A random id: it says nothing of the entry's value."
        ),
        json_schema_extra={"example": "9f2c4e1ab07d4c5e8a3b6d1f0e7c2a94"},
    )


class EnsureWorkspaceSeatData(BaseCommandData):
    """Wake the workspace seat for one workspace tuple and return the link its owner connects to."""

    tenant_id: str = Field(..., description="Tenant the workspace belongs to")
    conversation_id: str = Field(
        ..., description="Conversation identity; defines the workspace's lifetime (empty for a person's own workspace)")
    bundle_id: str = Field(default="", description="The skill's bundle, for a skill workspace; empty for the conversation workspace")
    skill_name: str = Field(default="", description="The skill, for a skill workspace; empty for the conversation workspace")
    image_stack: str = Field(..., description="Platform image stack the workspace runs on")
    owner_seat_id: str = Field(..., description="The worker seat dispatching into the workspace; its release takes the workspace along")
    oci_image_ref: str = Field(default="", description="The bundle's pinned exec image (image@sha256:...); names the bundle disk the seat's calls run in")
    call_id: str = Field(
        default="",
        description=(
            "Make a fresh workspace for this one call (its command id): keyed on the call instead of the conversation, "
            "marked fresh on its record, and discarded after the call with core.discard_workspace_seat"
        ),
        json_schema_extra={"example": "cmd_8f2a1c"},
    )
    network: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "A skill workspace's network policy ({\"mode\": \"none\" | \"hosts\" | \"open\", \"hosts\": [...]}). "
            "On Docker a limited one makes the workspace with no network of its own, behind a gate that holds the "
            "policy; a workspace made for another policy is made again. None keeps the workspace's own network. "
            "An open policy marked \"proxied\" is a conversation workspace whose proxy adds a person's credentials: "
            "on Docker it is made behind a gate too, and its \"entries\" (the Lockbox entries it was given, by "
            "name) are kept on its seat record"
        ),
        json_schema_extra={"example": {"mode": "hosts", "hosts": ["api.deepl.com"]}},
    )
    workspace_id: str = Field(
        default="",
        description=(
            "A person's own workspace (ws_ and 16 hex digits), kept beyond any one conversation: keyed on it instead "
            "of a conversation, at its own size, and refused once it is deleted. conversation_id, bundle_id, "
            "skill_name and call_id are empty with it"
        ),
        json_schema_extra={"example": "ws_3f9a0c1d2e4b5a69"},
    )


class ReleaseWorkspaceSeatData(BaseCommandData):
    """Release a workspace seat: hibernated with its memory where its host can and the caller wants it, else stopped; its volume stays."""

    seat_id: str = Field(..., description="Seat id returned by ensure_workspace_seat")
    tenant_id: str = Field(..., description="Tenant the workspace belongs to")
    keep_memory: bool = Field(
        default=True,
        description="Keep the seat's memory where its host can (a warm snapshot with its volume); false stops it with its volume kept",
        json_schema_extra={"example": True},
    )
    generation: int = Field(
        default=0,
        description="The ensure this release belongs to (its answer's generation); a release superseded by a newer ensure does nothing",
    )


class DiscardWorkspaceSeatData(BaseCommandData):
    """Stop a workspace seat and forget its volume; its record is retired."""

    seat_id: str = Field(..., description="Seat id returned by ensure_workspace_seat",
                         json_schema_extra={"example": "workspace_3f9c2a7b1d04"})
    tenant_id: str = Field(..., description="Tenant the workspace belongs to", json_schema_extra={"example": "acme"})
    generation: int = Field(
        default=0,
        description="The ensure this discard belongs to (its answer's generation); a discard superseded by a newer ensure does nothing",
        json_schema_extra={"example": 1},
    )


class DiscardConversationWorkspacesData(BaseCommandData):
    """Discard every workspace of deleted conversations, seat and volume."""

    tenant_id: str = Field(..., description="Tenant the conversations belong to", json_schema_extra={"example": "acme"})
    conversation_ids: List[str] = Field(
        ..., description="The deleted conversations: each one's own workspace, its skill workspaces and a call's go",
        json_schema_extra={"example": ["conv-1"]},
    )


class ReleaseMcpServerSeatData(BaseCommandData):
    """Release the MCP server seat of one MCP instance: hibernated where its host can and the caller wants it, else discarded."""

    seat_id: str = Field(..., description="Seat id returned by ensure_mcp_server_seat")
    tenant_id: str = Field(..., description="Tenant the instance belongs to")
    keep_memory: bool = Field(
        default=True,
        description="Keep the seat's memory where its host can (a warm snapshot); false discards the seat",
        json_schema_extra={"example": True},
    )
    generation: int = Field(
        default=0,
        description="The ensure this release belongs to (its answer's generation); a release superseded by a newer ensure does nothing",
    )


class ReleaseTenantSeatsData(BaseCommandData):
    """Release a tenant's seats: to zero (workers, then its side seats) or down to ``keep`` workers."""

    tenant_id: str = Field(..., description="Tenant whose seats to release.", json_schema_extra={"example": "acme"})
    keep: int = Field(
        default=0,
        description="Worker seats to leave running; 0 releases the workers and then the tenant's MCP server seats.",
        json_schema_extra={"example": 0},
    )
    reason: str = Field(default="operator", description="Recorded on the release for the audit trail.")
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the release.")
    include_valkey: bool = Field(
        default=False,
        description="After the release to zero, put the tenant's own Valkey to sleep, with no sleep grace. Needs keep 0.",
        json_schema_extra={"example": False},
    )
    valkey_wait_seconds: float = Field(
        default=120.0, ge=0.0, le=300.0,
        description="With include_valkey: seconds to keep asking while what a release leaves behind keeps the Valkey up: undrained entries, a busy gateway, or stopped seats whose records read running until the host observation retires them.",
        json_schema_extra={"example": 120.0},
    )


class RotateTenantKeyData(BaseCommandData):
    """Rotate an organization's encryption key: routine (no outage) or emergency (its search and workspaces move
    to the new key; an outage of that organization)."""

    tenant_id: str = Field(..., description="Organization whose key to rotate.", json_schema_extra={"example": "acme"})
    emergency: bool = Field(
        default=False,
        description=("Also move the organization's search and workspace authority to the new key: every seat of it is "
                     "released, its stored vectors and keyword entries are re-keyed before any seat starts again. "
                     "For an organization whose last emergency rotation did not finish its re-key, no key is made "
                     "and the re-key is finished."),
        json_schema_extra={"example": False},
    )
    reason: str = Field(default="operator", description="Why the key is rotated; the API puts it on the organization's Audit row.",
                        json_schema_extra={"example": "yearly"})
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the rotation.")


class ReleaseSeatData(BaseCommandData):
    """Release one seat with its role's usual outcome, under its tenant's seat lock."""

    seat_id: str = Field(..., min_length=1, description="The seat to release.", json_schema_extra={"example": "core_a1b2c3d4"})
    reason: str = Field(default="operator", description="Recorded on the release for the audit trail.")
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the release.")
    valkey_wait_seconds: float = Field(
        default=120.0, ge=0.0, le=300.0,
        description="For the tenant's own Valkey: seconds to keep asking while what a release leaves behind keeps the Valkey up: undrained entries, a busy gateway, or stopped seats whose records read running until the host observation retires them.",
        json_schema_extra={"example": 120.0},
    )


class DeleteTenantData(BaseCommandData):
    """Delete a disabled tenant everywhere: seats and snapshots, catalog and vault rows, Valkey keys."""

    tenant_id: str = Field(..., description="The disabled tenant to delete.", json_schema_extra={"example": "acme"})
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the delete.")


class DeleteProjectData(BaseCommandData):
    """Delete a disabled project and everything it holds: memory, conversations, files, tokens, settings."""

    tenant_id: str = Field(..., description="The project's organization.", json_schema_extra={"example": "acme"})
    project_id: str = Field(..., description="The disabled project to delete.", json_schema_extra={"example": "research"})
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the delete.")


class MoveTenantSeatsData(BaseCommandData):
    """Release a tenant and name the seat host where its seats wake next; versions and volumes are pushed to the bucket first."""

    tenant_id: str = Field(..., description="Tenant whose seats to move.", json_schema_extra={"example": "acme"})
    host_id: str = Field(
        default="",
        description="Target seat host id; empty picks the least loaded active host.",
        json_schema_extra={"example": "fc-host-2"},
    )
    reason: str = Field(default="operator", description="Recorded on the release for the audit trail.")
    push_wait_seconds: float = Field(
        default=120.0, ge=0.0, le=600.0,
        description="Seconds to wait for the hosts' pushes of the seats' versions and volumes (they run at once); when one is not in the bucket by then no seat is re-homed.",
    )
    requested_by: Optional[str] = Field(default=None, description="Principal requesting the move.")


class EnsureTenantSeatData(BaseCommandData):
    """Data payload for waking or claiming one worker seat for a tenant."""

    tenant_id: str = Field(
        ...,
        description="Tenant whose compute domain should have a listening worker.",
        json_schema_extra={"example": "acme"},
    )
    worker_id: Optional[str] = Field(
        default=None,
        description=(
            "Seat id to wake or claim. On Firecracker, omitted ids mint "
            "core_{uuid8} when no assigned seat exists."
        ),
        json_schema_extra={"example": "core_a1b2c3d4"},
    )
    timeout_seconds: int = Field(
        default=360,
        description="Seconds to wait for restore plus claim.",
        json_schema_extra={"example": 360},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID or service account requesting the seat.",
        json_schema_extra={"example": "motet-admin"},
    )


class EnsureSideSeatData(BaseCommandData):
    """Data payload for starting or waking a tenant's on-demand side seats of one kind."""

    tenant_id: str = Field(
        ...,
        description="Tenant whose seats should start and take work.",
        json_schema_extra={"example": "acme"},
    )
    timeout_seconds: int = Field(
        default=240,
        description="Seconds to wait for the seats to start and take work.",
        json_schema_extra={"example": 240},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID, service account or path requesting the seats.",
        json_schema_extra={"example": "wake_on_demand"},
    )


class EnsureMediaSeatData(EnsureSideSeatData):
    """Data payload for starting or waking a tenant's media seats (the core.media component)."""


class EnsureDeviceBrokerSeatData(EnsureSideSeatData):
    """Data payload for starting or waking a tenant's device broker seat (the core.device component)."""


class EnsureBundleSeatData(BaseCommandData):
    """Data payload for starting or waking a tenant's seat for one hosted bundle."""

    tenant_id: str = Field(
        ...,
        description="Tenant whose seat for the bundle should take work.",
        json_schema_extra={"example": "acme"},
    )
    bundle_id: str = Field(
        ...,
        description="Hosted bundle the seat runs; its pinned worker image comes from the bundle catalog.",
        json_schema_extra={"example": "sales"},
    )
    timeout_seconds: int = Field(
        default=240,
        description="Seconds to wait for the seat to start and take work.",
        json_schema_extra={"example": 240},
    )
    requested_by: Optional[str] = Field(
        default=None,
        description="Principal ID, service account or path requesting the seat.",
        json_schema_extra={"example": "wake_on_demand"},
    )


class TenantDomainListData(BaseCommandData):
    """Data payload for listing tenant compute domains."""

    include_workers: bool = Field(
        default=True,
        description="Include the live worker ids currently assigned to each tenant.",
        json_schema_extra={"example": True},
    )


class PrepareContextData(MessageFieldMixin, BaseCommandData):
    """Data payload for context preparation operations."""
    messages: List[Any] = Field(
        default_factory=list,
        description="Messages to prepare context for (Message-like dicts/objects).",
    )
    include_memory_recall: bool = Field(
        default=True,
        description="If True, include memory recall results during context preparation.",
    )
    max_context_tokens: Optional[int] = Field(
        default=None,
        description=(
            "How much of the conversation's history to keep, in tokens (characters / 4). None uses "
            "MOTET_HISTORY_TOKENS. System messages are always kept; past turns are cut whole, oldest first."
        ),
    )
    token_ratio: Optional[float] = Field(
        default=None, gt=0, le=10,
        description=(
            "Provider tokens per estimated token for the turn's model, from the conversation's previous turn on "
            "the same model (its first model call's reported prompt tokens against the estimate). Estimates are "
            "multiplied by it before the history is held to max_context_tokens. None counts characters / 4."
        ),
        json_schema_extra={"example": 1.12},
    )
    context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional execution/UI context used by context providers for deterministic policy decisions.",
    )
    analysis_metadata: Optional[Any] = Field(
        default=None,
        description=(
            "Conversation analysis result for this turn (ConversationAnalysisResult "
            "or a matching dict). None when the analysis slot is off or failed."
        ),
    )

    @field_validator("analysis_metadata", mode="before")
    @classmethod
    def _coerce_analysis_metadata(cls, v: Any) -> Any:
        if v is None or not isinstance(v, dict):
            return v
        from motet.core.orchestration.turn.hook_models import parse_analysis_result

        parsed = parse_analysis_result(v)
        return parsed if parsed is not None else v


class DeriveUploadTextData(BaseCommandData):
    """Data payload for deriving extracted text from an uploaded artifact."""
    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded source file")
    model_provider: Optional[str] = Field(
        default=None,
        description="Optional preferred model provider for derivations (e.g., OCR). If unset, defaults apply.",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Optional preferred model name for derivations (e.g., OCR). If unset, defaults apply.",
    )
    model_profile_name: Optional[str] = Field(
        default=None,
        description="Optional model profile name for routing/policy overrides.",
    )


class PrepareArtifactIndexData(BaseCommandData):
    """Data payload for preparing and indexing an artifact into artifact RAG."""

    source_artifact_id: str = Field(..., description="Original source artifact ID")
    derived_artifact_id: Optional[str] = Field(
        default=None,
        description="Optional derived artifact ID to prepare instead of the source payload",
    )
    strategy_id: Optional[str] = Field(default=None, description="Optional explicit preparation strategy override")
    force_reindex: bool = Field(
        default=False,
        description="If True, replace existing chunks for this source artifact before indexing",
    )
    retry_attempt: int = Field(
        default=0,
        ge=0,
        description="How many times this index job has been retried after its embedding failed; 0 for the first run",
    )


class RagRetrieveContextData(BaseCommandData):
    """Data payload for retrieving the artifact chunks that answer a question."""

    query_text: str = Field(..., description="User query text used for semantic artifact retrieval")
    scope: Literal["conversation", "principal", "project"] = Field(
        default="conversation",
        description=(
            "Retrieval scope: conversation (the caller's files in this conversation), principal (the caller's "
            "files and the project's shared files) or project (every file in the project; Manage search only)"
        ),
    )
    conversation_id: Optional[str] = Field(
        default=None,
        description="Conversation ID required when scope is conversation",
    )
    role: str = Field(default="user", description="Policy role used for artifact chunk filtering")
    artifact_ids: Optional[List[str]] = Field(
        default=None,
        description="Optional source artifact include-list",
    )
    artifact_tags: Optional[List[str]] = Field(
        default=None,
        description="Optional artifact tags that narrow retrieval within the selected scope",
    )
    top_k: Optional[int] = Field(default=None, ge=1, le=50, description="Maximum chunks to retrieve")
    similarity_threshold: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Minimum normalized similarity score",
    )
    token_budget: Optional[int] = Field(
        default=None,
        ge=1,
        description="Approximate token budget for the returned chunks' text",
    )
    hybrid_enabled: Optional[bool] = Field(
        default=None,
        description="Enable application-layer vector/keyword hybrid retrieval",
    )
    vector_weight: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Relative vector similarity weight for hybrid scoring",
    )
    lexical_weight: Optional[float] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Relative keyword/phrase match weight for hybrid scoring",
    )
    candidate_multiplier: Optional[int] = Field(
        default=None,
        ge=1,
        le=20,
        description="Over-fetch multiplier used before hybrid reranking",
    )


class DeriveUploadImageData(BaseCommandData):
    """Data payload for deriving image artifacts (thumb, base, detail) from an uploaded image."""
    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded source image")
    derivation_names: Optional[List[str]] = Field(
        default=None,
        description="List of derivation names to generate (default: ['thumb', 'base']). Options: 'thumb', 'base', 'detail'"
    )
    force_regenerate: bool = Field(
        default=False,
        description="If True, regenerate derivations even if they already exist"
    )


class DeriveVideoVisualsData(BaseCommandData):
    """Data payload for deriving poster/keyframes from an uploaded video."""

    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded source video")
    keyframe_strategy: str = Field(
        default="scene",
        description="Keyframe selection strategy: scene or interval",
        json_schema_extra={"example": "scene"},
    )
    max_keyframes: int = Field(default=12, le=60, description="Hard cap on extracted keyframes")
    force_regenerate: bool = Field(
        default=False,
        description="If True, regenerate derivations even if they already exist",
    )


class DeriveVideoTranscriptData(BaseCommandData):
    """Data payload for deriving a transcript from an uploaded video."""

    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded source video")
    force_regenerate: bool = Field(
        default=False,
        description="If True, regenerate the transcript even if one already exists",
    )


class DeriveOfficeEmbeddedImagesData(BaseCommandData):
    """Data payload for extracting embedded images from an uploaded office document."""

    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded DOCX/PPTX source document")
    image_derivation_names: Optional[List[str]] = Field(
        default_factory=lambda: ["thumb", "base"],
        description="Image derivations to generate for each embedded image artifact",
    )
    force_regenerate: bool = Field(
        default=False,
        description="If True, store embedded images even if prior extracted images exist for the source",
    )
    run_ocr: bool = Field(
        default=True,
        description="If True, dispatch OCR/indexing for each extracted embedded image",
    )
    model_provider: Optional[str] = Field(
        default=None,
        description="Optional preferred model provider for embedded image OCR.",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Optional preferred vision-capable model name for embedded image OCR.",
    )
    model_profile_name: Optional[str] = Field(
        default=None,
        description="Optional model profile name for routing/policy overrides.",
    )


class OCREmbeddedImageData(BaseCommandData):
    """Data payload for OCR/caption indexing of one embedded office image."""

    source_artifact_id: str = Field(..., description="Original office document artifact ID")
    image_artifact_id: str = Field(..., description="Embedded image artifact ID to OCR")
    content_type: str = Field(..., description="MIME type of the embedded image")
    model_provider: Optional[str] = Field(
        default=None,
        description="Optional preferred model provider for OCR.",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Optional preferred vision-capable model name for OCR.",
    )
    model_profile_name: Optional[str] = Field(
        default=None,
        description="Optional model profile name for routing/policy overrides.",
    )


class DerivePdfPageImagesData(BaseCommandData):
    """Data payload for deriving per-page images from an uploaded PDF."""

    source_artifact_id: str = Field(..., description="Artifact ID of the uploaded source PDF")
    dpi: int = Field(
        default=200,
        ge=72,
        le=600,
        description="Rasterization DPI when converting PDF pages to images. Higher = better OCR, slower/larger."
    )
    force_regenerate: bool = Field(
        default=False,
        description="If True, regenerate page images even if they already exist"
    )
    pages: Optional[List[int]] = Field(
        default=None,
        description="1-based pages to render; every page when omitted. OCR asks only for the pages it reads.",
    )


class OCRImagePageData(BaseCommandData):
    """Data payload for OCR extraction from an image page using vision models."""
    image_artifact_id: str = Field(..., description="Artifact ID of the image to OCR")
    content_type: str = Field(..., description="MIME type of the image (e.g., image/png)")
    page_num: Optional[int] = Field(
        default=None,
        description="Page number for reference (if from PDF)"
    )
    source_artifact_id: Optional[str] = Field(
        default=None,
        description="Source artifact ID (e.g., PDF) this page came from"
    )
    model_provider: Optional[str] = Field(
        default=None,
        description="Optional preferred model provider for OCR (e.g., 'openai', 'anthropic').",
    )
    model_name: Optional[str] = Field(
        default=None,
        description="Optional preferred vision-capable model name for OCR.",
    )
    model_profile_name: Optional[str] = Field(
        default=None,
        description="Optional model profile name for routing/policy overrides.",
    )


class ArtifactShareData(BaseCommandData):
    """Data payload for sharing one of the caller's files with its project, or no longer sharing it."""

    artifact_id: str = Field(..., description="The file to share (an artifact derived from it shares its source)")
    shared: bool = Field(default=True, description="True shares the file with the project; False stops sharing it")


class CreateArtifactData(BaseCommandData):
    """Data payload for creating an artifact and optionally triggering derivations."""

    payload: bytes = Field(..., description="Raw artifact bytes to store")
    content_type: str = Field(..., description="MIME type (e.g., application/pdf, image/png)")
    kind: str = Field(default="user_upload", description="Artifact kind (e.g., user_upload, tool_artifact)")
    filename: Optional[str] = Field(default=None, description="Original filename for metadata")
    conversation_id: Optional[str] = Field(default=None, description="Conversation ID to store in artifact metadata")
    metadata: Optional[Dict[str, Any]] = Field(default_factory=dict, description="Additional artifact metadata to store")
    prep_hints: Optional[ArtifactPrepHints] = Field(
        default=None,
        description="Structured preparation hints to store with artifact metadata.",
    )
    ttl_seconds: Optional[int] = Field(
        default=None,
        description="Optional artifact time-to-live in seconds for transient artifacts such as tool outputs.",
    )
    trigger_derivations: bool = Field(
        default=True,
        description="If True, trigger derivations based on content_type and kind (text extraction, image derivations).",
    )
    image_derivation_names: Optional[List[str]] = Field(
        default=None,
        description="If set and content_type is image/*, derive these image derivations (default: ['thumb','base','detail']).",
    )
    include_text_derivation_for_json: bool = Field(
        default=True,
        description="If True, treat application/json as eligible for text derivation trigger.",
    )

    @field_serializer('payload')
    def serialize_payload(self, value: bytes) -> str:
        """Base64-encode bytes for JSON serialization."""
        import base64
        return base64.b64encode(value).decode('utf-8')

    @field_validator('payload', mode='before')
    @classmethod
    def decode_base64_payload(cls, v):
        """Handle base64-encoded strings from JSON deserialization."""
        if isinstance(v, str):
            # Assume base64-encoded string from JSON transport
            import base64
            try:
                return base64.b64decode(v)
            except Exception:
                # A string that is not base64 is taken as UTF-8 text
                return v.encode('utf-8')
        return v

    @field_validator("prep_hints", mode="before")
    @classmethod
    def _coerce_prep_hints(cls, value: Any) -> Any:
        if value is None or isinstance(value, ArtifactPrepHints):
            return value
        if isinstance(value, dict):
            return ArtifactPrepHints.model_validate(value)
        return value

class FinalizeTurnData(MessageFieldMixin, BaseCommandData):
    """Data payload for turn finalization operations."""
    messages: List[Any] = Field(
        default_factory=list,
        description="Conversation messages involved in the finalized turn (Message-like dicts/objects).",
    )
    assistant_response: str = Field(
        default="",
        description="Final assistant response text to store with the conversation/memory.",
    )
    agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Qualified registry id for the agent that produced this turn (canonical transcript "
            "and assistant_response memory metadata). When omitted, resolved from execution context."
        ),
    )
    store_conversation: bool = Field(
        default=True,
        description="If True, store this turn in conversation history storage.",
    )
    update_memory: bool = Field(
        default=True,
        description="If True, update long-term memory based on this completed turn.",
    )
    root_turn: Optional[bool] = Field(
        default=None,
        description=(
            "Whether this turn belongs to the root (top-level) agent. "
            "False for sub-agent turns in panel/workflow executions. "
            "Propagated to transcript metadata for deterministic replay ordering."
        ),
    )
    root_agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Qualified id of the **conversation primary** agent for transcript replay ordering "
            "(e.g. core.default from the chat UI). Stored on transcript metadata so nested "
            "workflow agents can be ordered before this agent. When omitted, the turn author "
            "id is used."
        ),
    )
    transcript_sequence: Optional[int] = Field(
        default=None,
        description="Pre-reserved transcript sequence number for deterministic ordering.",
    )
    pending_action_carry: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "unconsumed pending-action marker to re-attach to this turn's "
            "root assistant message (deferral carry-forward). Already incremented and "
            "cap-checked by the reader in agent_turn; ignored when this turn's response "
            "itself asks a new question (a fresh proposal wins over carry)."
        ),
    )
    assistant_metadata: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Metadata stored on the turn's assistant message in the transcript, for the next "
            "turn to read from the latest root turn (for example the conversation's active "
            "skill ids)."
        ),
    )
    thinking_text: Optional[str] = Field(
        default=None,
        description=(
            "Provider reasoning for this turn, stored for conversation reload. "
            "Omitted from next-turn model replay."
        ),
    )
    thinking_ms: Optional[int] = Field(
        default=None,
        description=(
            "How long the agent thought this turn, in milliseconds, stored with "
            "thinking_text for conversation reload."
        ),
    )
    model_calls: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "The turn's model calls as their activity rows read (step, label, status, "
            "duration_ms, model), stored for conversation reload."
        ),
    )
    tool_summaries: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "Short tool name, status, and preview for conversation reload. "
            "Optional step is the loop iteration for sidebar Step N. "
            "Omitted from next-turn model replay. Not full tool payloads."
        ),
    )
    media: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "Artifact-backed image parts produced this turn for conversation "
            "reload. Same shape as the live end event media list. Omitted from "
            "next-turn model replay."
        ),
    )
    cost_usd: Optional[float] = Field(
        default=None,
        description=(
            "Estimated USD for this agent's priced model calls. "
            "Omitted when unpriced. Not next-turn model replay content."
        ),
    )
    history_sent: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "How much of the conversation this turn's model was sent: history tokens, the history size "
            "and the limit that set it, turns sent and left out, prompt and cached tokens. "
            "Display only; not next-turn model replay content."
        ),
    )
    spawn_children: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "Card pointers to isolated spawn conversations created this turn. "
            "Omitted from next-turn model replay."
        ),
    )


class TurnOptions(BaseModel):
    """What the caller of an agent turn may ask for, beyond its model and limits. Any other key is refused."""

    model_config = ConfigDict(extra="forbid")

    mode: Optional[str] = Field(
        default=None,
        description="auto (the default), no_tools (a direct reply) or agentic (skip the trivial-turn gate).",
        json_schema_extra={"example": "no_tools"},
    )
    page_context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="The page the person is on (current_page, page_state), for agents with the page-context hook.",
    )
    handback_tools: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Tool schemas the caller runs itself: a call to one ends the turn as suspended and hands it back.",
    )
    handback_tool_names: Optional[List[str]] = Field(
        default=None,
        description="Names of tools the caller runs itself (their schemas are already in the agent's list).",
    )
    max_tools: Optional[int] = Field(
        default=None, ge=1, le=100,
        description="Most tool schemas offered per model call when the agent sets none.",
    )
    continue_after_budget: bool = Field(
        default=False,
        description="Start a new turn with a fresh budget after one that stopped on max_iterations or max_model_calls.",
    )
    prefilled_tool_calls: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description=(
            "The turn's first tool calls ({tool_name, arguments}), run instead of a planning model call. Each "
            "passes the checks a call through core.tool_call passes."
        ),
    )


class TurnOverrides(BaseModel):
    """A turn's model, temperature and limits. A limit is a positive number and only lowers the agent's own."""

    model_config = ConfigDict(extra="forbid")

    model_provider: Optional[str] = Field(default=None, description="Provider, e.g. anthropic.")
    model_name: Optional[str] = Field(default=None, description="Model id, e.g. claude-haiku-5-5.")
    model_profile_name: Optional[str] = Field(default=None, description="Model profile for routing.")
    enable_thinking: Optional[bool] = Field(default=None, description="Ask the model to think, where it can.")
    reasoning_effort: Optional[str] = Field(default=None, description="none, low, medium, high, xhigh or max.")
    temperature: Optional[float] = Field(default=None, ge=0, le=2, description="Sampling temperature, 0 to 2.")
    max_cost_usd: Optional[float] = Field(
        default=None, gt=0, strict=True, description="Lower the turn's dollar limit; ignored when not under the agent's."
    )
    max_prompt_tokens: Optional[int] = Field(
        default=None, gt=0, strict=True, description="Lower the turn's prompt-token limit; ignored when not under the agent's."
    )
    max_model_calls: Optional[int] = Field(
        default=None, gt=0, strict=True, description="Lower the turn's model-call limit; ignored when not under the agent's."
    )


class AgentTurnData(MessageFieldMixin, BaseCommandData):
    """Data payload for registry-driven agent turn execution."""

    agent_id: Optional[str] = Field(
        default=None,
        description="Agent identifier (qualified or alias). None resolves to core.default.",
    )
    messages: List[Any] = Field(
        default_factory=list,
        description=(
            "Messages for the current turn. Must be a list of {role, content} items "
            '(Message-like dict/object), e.g. [{"role": "user", "content": "..."}].'
        ),
    )
    context: Optional[TurnOptions] = Field(
        default=None,
        description=(
            "What the caller asks of this turn: mode, page_context, handback tools, max_tools, Continue and "
            "prefilled tool calls. Any other key is refused."
        ),
    )
    overrides: Optional[TurnOverrides] = Field(
        default=None,
        description="The turn's model, temperature and lower limits.",
    )
    output_contract: Optional[OutputContract] = Field(
        default=None,
        description=(
            "Per-call structured-output contract. Wins over the agent default. "
            "Constrains one finalize model call after the loop stops."
        ),
    )

    @field_validator("output_contract", mode="before")
    @classmethod
    def _coerce_turn_output_contract(cls, v: Any) -> Optional[OutputContract]:
        if v is None:
            return None
        if isinstance(v, OutputContract):
            return v
        if isinstance(v, dict):
            return OutputContract(**v)
        raise ValueError(f"output_contract must be OutputContract or dict, got {type(v).__name__}")


class PageContextData(MessageFieldMixin, BaseCommandData):
    """Data payload for page-context turn hook injection."""
    messages: List[Any] = Field(
        default_factory=list,
        description="Current turn messages (optional; used for context-sensitive hook logic).",
    )
    context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Request context containing page_context/current_page/page_state metadata.",
    )


# Workflow Commands
class ModelListData(BaseCommandData):
    """Data payload for core.model_list: the configured models as descriptors."""
    provider: Optional[str] = Field(
        default=None,
        description="Optional provider filter, e.g. 'openai'.",
    )


class WorkflowListData(BaseCommandData):
    """Data payload for workflow listing operations."""
    bundle_id: Optional[str] = Field(
        default=None,
        description="Optional bundle namespace filter (e.g. 'calculator' for calculator.* workflows).",
    )
    name_contains: Optional[str] = Field(
        default=None,
        description="Optional case-insensitive substring filter over workflow_id and description.",
    )
    include_steps: bool = Field(
        default=False,
        description="If True, include step payloads in each workflow entry.",
    )
    limit: Optional[int] = Field(
        default=100,
        description="Maximum number of workflows to return.",
    )
    offset: int = Field(
        default=0,
        description="Number of workflows to skip (for pagination).",
    )


class WorkflowExecutionData(BaseCommandData):
    """Data payload for workflow execution operations."""
    workflow_id: str = Field(default="", description="Workflow identifier (optional, depending on workflow source).")
    workflow_name: str = Field(default="", description="Human-readable workflow name.")
    workflow_steps: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Ordered list of workflow steps to execute (workflow-specific structure).",
    )
    max_parallel_steps: int = Field(default=3, description="Maximum number of workflow steps to run in parallel.")
    enable_parallel_execution: bool = Field(default=True, description="If True, allow parallel execution of independent steps.")
    retry_failed_steps: bool = Field(default=True, description="If True, retry failed steps up to max_step_retries.")
    max_step_retries: int = Field(default=2, description="Maximum retries per step when retry_failed_steps is True.")
    context: Dict[str, Any] = Field(
        default_factory=dict,
        description="Workflow context for parameter substitution and step templating (free-form key/value).",
    )
    description: str = Field(default="", description="Workflow description / summary.")
    handback_tools: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Client tool schemas for ownership=handback steps (non-agent workflow entry; issue #149).",
    )
    conversation_scope: Optional[Literal["inherit", "run"]] = Field(
        default=None,
        description=(
            "Which conversation this run's steps use. Omit to use the registered "
            "workflow's conversation_scope. inherit uses the caller. run mints "
            "one child for the whole execution so every step shares it."
        ),
        json_schema_extra={"example": "run"},
    )
    # conversation_history inherited from BaseCommandData with automatic Message conversion
    # reasoning_task inherited from BaseCommandData


class ResumeWorkflowData(BaseCommandData):
    """Tagged resume payload for a paused workflow run (issue #149)."""

    workflow_run_id: str = Field(
        default="",
        description="Paused workflow run id from the WorkflowCheckpoint.",
    )
    interaction_id: Optional[str] = Field(
        default=None,
        description="Optional pending interaction id used to resolve workflow_run_id via index.",
    )
    kind: str = Field(
        default="handback_tools",
        description=(
            "Resume kind: handback_tools | elicitation | confirmation | oauth | operator."
        ),
    )
    resume_epoch: Optional[int] = Field(
        default=None,
        description="Optional expected resume_epoch; claim rejects mismatch (idempotency).",
    )
    observations: List[Dict[str, Any]] = Field(
        default_factory=list,
        description="Handback observations: [{tool_call_id, content}, ...] for kind=handback_tools.",
    )
    answers: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Structured elicitation answers for kind=elicitation.",
    )
    decision: Optional[str] = Field(
        default=None,
        description="approve | reject for kind=confirmation.",
    )
    edited_parameters: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional edited tool parameters when confirming with edits.",
    )
    auth_status: Optional[str] = Field(
        default=None,
        description="completed | failed for kind=oauth.",
    )


class WorkflowRunsListData(BaseCommandData):
    """List the paused workflow runs of the current project: the caller's own, or every person's for the
    organization's admin."""

    status: str = Field(
        default="paused",
        description="Filter: paused (default). Other values reserved for future expansion.",
    )
    limit: int = Field(default=50, description="Max runs to return.")
    offset: int = Field(default=0, description="Pagination offset.")


class WorkflowRunControlData(BaseCommandData):
    """Pause or cancel a checkpointed workflow run: the caller's own, or any person's for the organization's
    admin."""

    workflow_run_id: str = Field(
        ...,
        description="Workflow run id to pause or cancel.",
    )
    action: str = Field(
        ...,
        description="pause | cancel",
    )
    reason: Optional[str] = Field(
        default=None,
        description="Optional reason recorded on the control signal / cancel.",
    )


# Conversation Analysis Commands
class ConversationAnalysisData(MessageFieldMixin, BaseCommandData):
    """Data payload for conversation analysis operations."""
    analysis_type: str = Field(
        default="complexity",
        description="Analysis type to run (e.g., 'complexity', 'intent', 'sentiment').",
    )
    messages: List[Any] = Field(
        default_factory=list,
        description="Messages to analyze (Message-like dicts/objects).",
    )
    conversation_context: Optional[List[Any]] = Field(
        default=None,
        description="Optional additional conversation context messages (Message-like dicts/objects).",
    )
    analysis_model: Optional[str] = Field(
        default=None,
        description="Optional model name to use for analysis (provider-specific).",
    )
    analysis_dimensions: Optional[List[str]] = Field(
        default=None,
        description="Optional list of analysis dimensions to compute (analysis-type specific).",
    )
    
    @field_validator('conversation_context', mode='before')
    @classmethod
    def convert_conversation_context(cls, v):
        """Automatically convert message dicts to Message objects (conversation_context-specific)"""
        from motet.core.commands.base_command_data import _deserialize_messages
        return _deserialize_messages(v)


# Schedule Commands
class ScheduleData(BaseModel):
    """Data payload for schedule operations - simplified to avoid field conflicts."""
    
    # Target command to schedule
    target_command_type: str = Field(
        ...,
        description=("Command type to schedule: a core command any member may run (an agent turn, a tool, a workflow, "
                     "a model call, memory, conversations) or a command of an installed bundle."),
    )
    target_command_data: Dict[str, Any] = Field(
        ...,
        description="Command payload/data for the target command type (must match that command's schema).",
    )
    
    # Schedule metadata
    name: Optional[str] = Field(
        default=None,
        description="Optional human-readable schedule name.",
    )
    
    # Scheduling parameters
    schedule_type: str = Field(
        ...,
        description="Schedule type: 'immediate', 'delayed' or 'recurring'.",
    )
    scheduled_at: Optional[datetime] = Field(
        default=None,
        description="For delayed schedules: datetime at which to execute the command (UTC recommended).",
    )
    delay_seconds: Optional[int] = Field(
        default=None,
        description=(
            "For delayed schedules: relative delay from schedule-creation time in seconds. "
            "Alternative to scheduled_at; resolved to an absolute UTC scheduled_at at create time."
        ),
    )
    cron_expression: Optional[str] = Field(
        default=None,
        description="For recurring schedules: cron expression (e.g., '*/5 * * * *').",
    )
    interval_seconds: Optional[int] = Field(
        default=None,
        description="For recurring schedules: interval in seconds (alternative to cron_expression).",
    )
    timezone: Optional[str] = Field(
        default=None,
        description="For a cron schedule: the IANA time zone its expression is read in, across daylight saving "
                    "(unset: UTC).",
        json_schema_extra={"example": "America/New_York"},
    )
    max_executions: Optional[int] = Field(
        default=None,
        ge=1,
        description="For recurring schedules: stop after this many runs (unset: no limit).",
        json_schema_extra={"example": 3},
    )
    recurring_until: Optional[datetime] = Field(
        default=None,
        description="For recurring schedules: stop running after this time (ISO 8601; a time without an offset is UTC; unset: no end).",
        json_schema_extra={"example": "2026-12-31T00:00:00Z"},
    )
    @field_validator("schedule_type", mode="before")
    @classmethod
    def _schedule_type_is_supported(cls, v: Any) -> str:
        """immediate, delayed or recurring (any case); conditional and anything else are refused."""
        from motet.core.commands.distributed_types import parse_schedule_type

        return parse_schedule_type(v).value

    @field_validator("timezone")
    @classmethod
    def _timezone_is_iana(cls, v: Optional[str]) -> Optional[str]:
        """An IANA time zone name, or none."""
        from motet.core.orchestration.scheduling.cron_utils import timezone_problem

        problem = timezone_problem(v)
        if problem:
            raise ValueError(problem)
        return v or None

    @field_validator("recurring_until")
    @classmethod
    def _recurring_until_is_utc(cls, v: Optional[datetime]) -> Optional[datetime]:
        """A time without an offset is UTC: the scheduler compares it with an aware now."""
        if v is not None and v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v

    # Command parameters
    timeout_seconds: int = Field(
        default=300,
        description="Timeout for the scheduled command execution (seconds).",
    )
    max_retries: int = Field(
        default=3,
        description="Maximum retry attempts for the scheduled command execution.",
    )
    # Full execution context for the scheduled command run (agent_id, surface_id, principal_roles,
    # model_provider, model_name, model_profile_name, enable_thinking, reasoning_effort, etc.).
    # Written to the target command's distributed_context.metadata at schedule creation.
    schedule_context: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Execution context dict stored on the target command envelope metadata. Carries model, chat, and surface context for scheduled runs.",
    )
    owner_bundle: Optional[str] = Field(
        default=None,
        description=(
            "The bundle whose code sends this request, set by the runtime from the running bundle "
            "(a request from bundle code naming another bundle is refused)"
        ),
        json_schema_extra={"example": "app-builder"},
    )
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert this ScheduleData instance to a dictionary."""
        return self.model_dump()


# Concurrency Commands (ADR-0023)
class ScheduleChangeData(BaseCommandData):
    """Suspend, resume, cancel or delete one of the caller's schedules."""

    schedule_id: str = Field(
        ...,
        description="The schedule to change",
        json_schema_extra={"example": "9b2f6c1e-4d1a-4c5e-9f0a-2b7d3c4e5f6a"},
    )
    action: Literal["suspend", "resume", "cancel", "delete"] = Field(
        ...,
        description="suspend (pause), resume (a paused schedule), cancel (keep it, never fire again) or delete",
        json_schema_extra={"example": "suspend"},
    )
    owner_bundle: Optional[str] = Field(
        default=None,
        description=(
            "The bundle whose code sends this request, set by the runtime from the running bundle "
            "(only that bundle's schedules may be changed; a request from bundle code naming another bundle is refused)"
        ),
        json_schema_extra={"example": "app-builder"},
    )


class ConversationShelfData(BaseCommandData):
    """One of the caller's tenant's shelved conversations, in the caller's project: put it back into Valkey."""

    conversation_id: str = Field(..., min_length=1, description="The conversation",
                                 json_schema_extra={"example": "c0ffee00-1111-2222-3333-444455556666"})


class ConversationShelfPageData(BaseCommandData):
    """A page of a shelved conversation's turns, read from Postgres and returned sealed."""

    conversation_id: str = Field(..., min_length=1, description="The conversation",
                                 json_schema_extra={"example": "c0ffee00-1111-2222-3333-444455556666"})
    before: Optional[int] = Field(default=None, ge=0,
                                  description="Turns with a sequence below this one (the newest when unset)",
                                  json_schema_extra={"example": 120})
    count: int = Field(default=50, ge=1, le=1000, description="Most transcript rows to return",
                       json_schema_extra={"example": 50})


class ConversationShelfSearchData(BaseCommandData):
    """Exchanges of shelved conversations nearest a query vector, scored on the platform from Postgres."""

    conversation_ids: List[str] = Field(..., min_length=1, max_length=20, description="The shelved conversations",
                                        json_schema_extra={"example": ["c0ffee00-1111-2222-3333-444455556666"]})
    query_vector: str = Field(..., min_length=4,
                              description="The query's vector in the stored form (float32 bytes, base64)",
                              json_schema_extra={"example": "AACAPwAAAEA="})
    per_conversation: int = Field(default=3, ge=1, le=20, description="Best exchanges to return per conversation",
                                  json_schema_extra={"example": 3})


class ConversationOlderSearchData(BaseCommandData):
    """The detailed search: every shelved exchange of the asking person in the project, compared with a query vector
    on the platform from Postgres."""

    query_vector: str = Field(..., min_length=4,
                              description="The query's vector in the stored form (float32 bytes, base64)",
                              json_schema_extra={"example": "AACAPwAAAEA="})
    limit: int = Field(default=50, ge=1, le=100, description="Best exchanges to return",
                       json_schema_extra={"example": 50})
    at_from: Optional[float] = Field(default=None, description="Only exchanges at or after this time (epoch seconds)",
                                     json_schema_extra={"example": 1764547200.0})
    at_to: Optional[float] = Field(default=None, description="Only exchanges before this time (epoch seconds)",
                                   json_schema_extra={"example": 1767225600.0})


class ScheduleListData(BaseCommandData):
    """List the caller's schedules: its tenant and project, its own when it names a principal."""

    status: Optional[str] = Field(
        default=None,
        description="Only schedules in this status: active, paused, completed, cancelled, failed or expired",
        json_schema_extra={"example": "active"},
    )
    schedule_type: Optional[str] = Field(
        default=None,
        description="Only schedules of this type: immediate, delayed or recurring",
        json_schema_extra={"example": "recurring"},
    )
    limit: int = Field(default=50, ge=1, le=200, description="Most schedules to return",
                       json_schema_extra={"example": 50})
    offset: int = Field(default=0, ge=0, description="Schedules to skip", json_schema_extra={"example": 0})
    include_metadata: bool = Field(
        default=True,
        description="Include each schedule's timing, targeting and failure fields",
        json_schema_extra={"example": True},
    )
    schedule_id: Optional[str] = Field(
        default=None,
        description="Only this schedule (empty listing when it is not the caller's)",
        json_schema_extra={"example": "9b2f6c1e-4d1a-4c5e-9f0a-2b7d3c4e5f6a"},
    )
    own: bool = Field(
        default=False,
        description=(
            "With schedule_id: list it only when the caller created it, in the caller's project (a schedule with "
            "no creator is nobody's), the rule for approving a schedule to use the caller's accounts"
        ),
        json_schema_extra={"example": True},
    )
    owner_bundle: Optional[str] = Field(
        default=None,
        description=(
            "The bundle whose code sends this request, set by the runtime from the running bundle "
            "(only that bundle's schedules are listed; a request from bundle code naming another bundle is refused)"
        ),
        json_schema_extra={"example": "app-builder"},
    )


class AdminReadData(BaseCommandData):
    """One read-only admin tool, run by the platform for a platform admin's turn."""

    tool: str = Field(..., description="The admin tool to run (a motet_admin.* name)",
                      json_schema_extra={"example": "motet_admin.get_worker_summary"})
    params: Dict[str, Any] = Field(default_factory=dict, description="The tool's own parameters",
                                   json_schema_extra={"example": {"limit": 20}})


class ProviderKeyCheckData(BaseCommandData):
    """Check the organization's staged provider key from its own seat."""

    provider: str = Field(..., description="The provider whose staged key to check", json_schema_extra={"example": "openai"})


class GatherCommandData(BaseCommandData):
    """
    Data payload for parallel command execution.

    GatherCommand executes multiple commands in parallel across
    distributed workers, aggregating results based on the specified strategy.
    """
    commands: List[str] = Field(
        default_factory=list,
        description="List of serialized command transport JSON strings to execute in parallel.",
    )
    aggregation_strategy: str = Field(
        default="all_results",
        description="Result aggregation strategy. 'all_results' returns every child result in input order.",
    )
    fail_fast: bool = Field(
        default=False,
        description="If True, stop on first failure (may return partial results depending on strategy).",
    )
    max_parallel: Optional[int] = Field(
        default=None,
        description="Optional limit on concurrent execution fan-out.",
    )


class MapCommandData(BaseCommandData):
    """
    Data payload for batch processing with the same command type.
    
    MapCommand applies the same command template to multiple input sets,
    similar to Python's map function but distributed across workers.
    """
    command_type: str = Field(
        ...,
        description="Type of command to instantiate for each input (e.g., 'core.tool_execution').",
    )
    command_template: Dict[str, Any] = Field(
        ...,
        description="Base command payload shared across all executions (merged with each entry in inputs).",
    )
    inputs: List[Dict[str, Any]] = Field(
        ...,
        description="List of per-execution input payload overrides to apply to the command_template.",
    )
    batch_size: Optional[int] = Field(
        default=None,
        description="Optional concurrency limit: process N inputs at a time.",
    )
    aggregation_strategy: str = Field(
        default="all_results",
        description="Result aggregation strategy. 'all_results' returns every child result in input order.",
    )
    fail_fast: bool = Field(
        default=False,
        description="If True, stop processing on the first failure.",
    )


# ========================================
# Self-Registration of Core Data Classes
# ========================================
# This block runs automatically when the module is imported, registering
# all core command data classes with the global registry.
# No circular imports: command_data_registry doesn't import this module.

def _register_core_data_classes():
    """Register all core command data classes."""
    registry = command_data_registry
    
    # Model commands
    registry.register("core.model_inference", ModelInferenceData)
    registry.register("core.model_stream", ModelStreamData)
    registry.register("core.embedding_generation", EmbeddingData)
    registry.register("core.image_generation", ImageGenerationData)
    
    # Tool commands
    registry.register("core.tool_execution", ToolExecutionData)
    registry.register("core.tool_list", ToolListData)
    registry.register("core.tool_discovery", ToolDiscoveryData)
    registry.register("core.loop_sample", LoopSampleData)
    registry.register("core.agent_list", AgentListData)
    
    # Note: AgentData is registered in react/agent_data.py (same pattern as AgenticLoopData)
    
    # Planning commands
    
    # Memory commands
    registry.register("core.memory_store", MemoryStoreData)
    registry.register("core.memory_vector_index", MemoryVectorIndexData)
    registry.register("core.memory_forget", MemoryForgetData)
    registry.register("core.memory_index_exchange", MemoryIndexExchangeData)
    registry.register("core.memory_after_turn", MemoryAfterTurnData)
    registry.register("core.conversation_search", ConversationSearchData)
    registry.register("core.memory_recall", MemoryRecallData)
    
    # Orchestration commands
    registry.register("core.prepare_context", PrepareContextData)
    registry.register("core.derive_upload_text", DeriveUploadTextData)
    registry.register("core.derive_upload_image", DeriveUploadImageData)
    registry.register("core.derive_video_visuals", DeriveVideoVisualsData)
    registry.register("core.derive_video_transcript", DeriveVideoTranscriptData)
    registry.register("core.derive_office_embedded_images", DeriveOfficeEmbeddedImagesData)
    registry.register("core.ocr_embedded_image", OCREmbeddedImageData)
    registry.register("core.derive_pdf_page_images", DerivePdfPageImagesData)
    registry.register("core.ocr_image_page", OCRImagePageData)
    registry.register("core.create_artifact", CreateArtifactData)
    registry.register("core.prepare_artifact_index", PrepareArtifactIndexData)
    registry.register("core.rag_retrieve_context", RagRetrieveContextData)
    registry.register("core.finalize_turn", FinalizeTurnData)
    registry.register("core.page_context", PageContextData)
    registry.register("core.agent_turn", AgentTurnData)
    
    # Workflow commands
    registry.register("core.workflow_list", WorkflowListData)
    registry.register("core.workflow_execution", WorkflowExecutionData)
    # registry.register("full_workflow", FullWorkflowData)  # REMOVED - ADR-0049
    
    # Conversation analysis commands
    registry.register("core.conversation_analysis", ConversationAnalysisData)
    
    # Schedule commands
    registry.register("core.schedule", ScheduleData)
    
    # Concurrency commands (ADR-0023)
    registry.register("core.gather", GatherCommandData)
    registry.register("core.map", MapCommandData)


# Auto-register on module import
_register_core_data_classes()


# ========================================
# Lookup helpers
# ========================================
# These functions delegate to command_data_registry.

def get_command_data_class(command_type: str) -> Optional[type]:
    """
    Get the command data class for a given command type.
    
    Delegates to command_data_registry.get() for unified lookup.
    If not found and command_type does not start with "core.", tries "core." + command_type
    so that bare names (e.g. "agent_turn") resolve to core-registered types ("core.agent_turn").
    
    Args:
        command_type: Type of command
        
    Returns:
        Command data class or None if not found
    """
    data_class = command_data_registry.get(command_type)
    if data_class is None and not command_type.startswith("core."):
        data_class = command_data_registry.get("core." + command_type)
    return data_class


def validate_command_data(command_type: str, command_data: Any) -> Optional[str]:
    """
    Validate a ``command_data`` payload against the registered data class.

    Returns None when the payload is usable, otherwise an actionable error string
    suitable for returning to an LLM or API caller.

    Unknown keys are rejected rather than ignored. Pydantic drops extras silently,
    which let malformed payloads (e.g. ``core.agent_turn`` with ``message`` instead
    of ``messages``) be accepted at schedule-creation time and then fail much later
    in a worker, once per firing, with an unrelated-looking provider error.

    Args:
        command_type: Target command type (bare names resolve against "core.")
        command_data: Payload the caller intends to send as the command's data model

    Returns:
        Error message string, or None when valid
    """
    if not isinstance(command_data, dict):
        return f"command_data must be an object, got {type(command_data).__name__}"

    data_class = get_command_data_class(command_type)
    if data_class is None:
        # Unregistered command types (e.g. bundle-provided) have no schema to check.
        return None

    unknown_keys = unknown_command_data_keys(data_class, command_data)
    if unknown_keys:
        known_keys = set(getattr(data_class, "model_fields", None) or {})
        # The overwhelmingly common mistake is a single-string turn input under a
        # misnamed key; point straight at the canonical shape so an LLM caller can
        # self-correct in one retry.
        hint = ""
        if "messages" in known_keys and any(
            key in ("message", "prompt", "input", "text") for key in unknown_keys
        ):
            hint = ' Did you mean "messages": [{"role": "user", "content": "..."}]?'
        return (
            f"unknown command_data field(s) for {command_type}: {', '.join(unknown_keys)}. "
            f"Valid fields: {', '.join(sorted(known_keys))}. "
            "Call command_describe for the full schema."
            f"{hint}"
        )

    try:
        data_class(**command_data)
    except Exception as exc:
        return (
            f"invalid command_data for {command_type}: {exc}. "
            "Call command_describe for the full schema."
        )
    return None


def create_command_data(command_type: str, **kwargs) -> BaseCommandData:
    """
    Create a command data instance for a given command type.
    
    Args:
        command_type: Type of command
        **kwargs: Arguments for the command data class
        
    Returns:
        Command data instance
        
    Raises:
        ValueError: If command type is not supported
    """
    data_class = get_command_data_class(command_type)
    if not data_class:
        raise ValueError(f"Unsupported command type: {command_type}")
    return data_class(**kwargs)


def get_all_command_data_classes() -> Dict[str, type]:
    """
    Get all available command data classes.
    
    Delegates to command_data_registry.get_all().
    
    Returns:
        Dictionary mapping command types to their data classes
    """
    return command_data_registry.get_all()


def get_command_types() -> List[str]:
    """
    Get all available command types.
    
    Delegates to command_data_registry.get_types().
    
    Returns:
        List of command type strings
    """
    return command_data_registry.get_types()
