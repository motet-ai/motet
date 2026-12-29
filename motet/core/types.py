"""
Motet - Type Definitions

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-26

Description:
    Core type definitions for the Motet distributed framework.
    Provides message, response, tool, and capability type definitions.

    additions:
    - `Message.content_parts`: Provider-agnostic multimodal inputs (text + artifact references like images).
    - `RequestContext`: Request-scoped identity/isolation/budgets used by providers/renderers (kept separate
    from `model_settings`, which is reserved for model tuning like temperature/max_tokens).

    additions:
    - `DEFAULT_MODEL_PROVIDER` / `DEFAULT_MODEL_NAME`: the stack's default chat model (Config's defaults and
    the fallback when a turn names no model).
    - `ReasoningEffort` / `REASONING_EFFORT_LADDER` / `normalize_reasoning_effort`: the canonical
    reasoning-effort vocabulary (`none < low < medium < high < xhigh < max`) shared by orchestration and
    every provider adapter, plus the clamping used to map it onto provider-supported subsets.

Dependencies:
    - datetime: Time and date handling
    - enum: Enumeration types
    - typing: Type hints and protocols
    - pydantic: Data validation and serialization

Usage:
    from motet.core.types import Message, Response, Tool, AgentCapability, RequestContext
    
    # Create message
    message = Message(role="user", content="Hello")

    # Provide request-scoped context for secure artifact access (multimodal, tools, etc.)
    ctx = RequestContext(tenant_id="acme", principal_id="user-123", enable_multimodal=True)
    
    # Create tool
    tool = Tool(name="calculator", description="Performs calculations")

    rows = serialize_memory_items([MemoryItem(id="m1", type="note", content="hello")])

    # A fact: a principal-scope row with its provenance and validity
    fact = MemoryItem(id="f1", type="fact", content="You live in Lisbon", scope_type="principal",
                      fact=FactRecord(kind=FactKind.PROFILE, source=FactSource.USER_STATED, subject="home city"))

    # Clamp a canonical reasoning effort onto what a provider actually accepts
    effort = normalize_reasoning_effort("max", supported=("low", "medium", "high", "xhigh"))  # -> "xhigh"

Notes:
    - Provides core type definitions
    - Includes pydantic models for validation
    - Supports protocol definitions
    - Integrates across the entire framework
    - ``AUTHORED_PROMPT_KEY`` in ``Message.metadata`` marks an authored system
      prompt, whose tool names ``model.py`` converts for the model
    - ``FactRecord`` (``FactKind``, ``FactSource``, ``FactEvidence``,
      ``FactSensitivity``) is sealed inside a fact's ``MemoryItem``; the
      memory manager writes and supersedes it (``motet.core.memory.facts``)
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional, Protocol, Callable, Tuple, TypeVar, Union, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Role(str, Enum):
    system = "system"
    user = "user"
    assistant = "assistant"
    tool = "tool"


#: ``Message.metadata`` key marking a system prompt Motet or a bundle author
#: wrote (an agent's ``system_prompt``, Motet's own prompts), as opposed to
#: data such as injected memories or a client's system message. Tool names in
#: a marked message are written canonically; ``model.py`` shows the model each
#: known one in wire form, as it does for tool descriptions.
AUTHORED_PROMPT_KEY = "authored_prompt"


class Message(BaseModel):
    # Pydantic core honors this key; it is not in the ConfigDict TypedDict stub (use cast for the checker).
    model_config = cast(ConfigDict, {"ser_json_exclude_none": True})  # Exclude None values when serializing
    
    role: str = Field(description="Message author role: system|user|assistant|tool")
    content: str
    agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Qualified registry id of the agent that produced this message "
            "(assistant/tool turns). Set on persisted canonical transcript messages when known."
        ),
    )
    parent_agent_id: Optional[str] = Field(
        default=None,
        description=(
            "Qualified registry id of the agent that started this loop when the author is nested "
            "(for example a core.spawn_agents child). Omitted on the conversation-primary agent."
        ),
    )
    # ADR-0062: Provider-agnostic multimodal content parts
    #
    # Precedence rule (required):
    # - If content_parts is present and non-empty, renderers MUST use content_parts as model input
    #   and SHOULD treat `content` as a text-only fallback/summary for text-only consumers/logging.
    # - Avoid double-injection: do not duplicate injected attachment text in both content and parts.
    content_parts: Optional[List["ContentPart"]] = Field(
        default=None,
        description="Optional provider-agnostic multimodal parts. Takes precedence over `content` when present.",
    )
    name: Optional[str] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    tool_calls_canonical: Optional[List["ToolCallRequest"]] = Field(
        default=None,
        description=(
            'Assistant tool-call proposals as ToolCallRequest. Unknown keys such as a ChatCompletions ``tool_calls`` list are ignored.'
        ),
    )
    tool_call_id: Optional[str] = None  # For tool messages (response to a tool call)

    attachments: Optional[List[Dict[str, Any]]] = Field(default=None, description="List of UploadAttachment objects")
    # ADR-0064 R10: Canonical reasoning storage for multi-turn replay
    reasoning_content: Optional[str] = Field(
        default=None,
        description="Reasoning text for this assistant turn; required for replay by providers that expect it (e.g. Moonshot).",
    )
    reasoning_blocks: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Opaque reasoning blocks for exact replay (e.g. Anthropic thinking blocks with signature).",
    )


#: ``Message.metadata`` of a tool message: the artifact that holds the call's whole result.
TOOL_ARTIFACT_KEY = "artifact_id"
#: ``metadata`` key of a sub-agent run's own message as its turn stores it: a reply that called tools, or a
#: tool's result as the model read it.
RUN_STEP_KEY = "run_step"

#: ``Message.metadata``: the message arrived while a turn was running (who sent it, its id, when the loop read it).
INBOX_METADATA_KEY = "inbox"
#: Who sent it: a person, the agent that started this sub-agent, Motet, with the result of work the loop started, or
#: the agent of another of the person's conversations, asking this one.
SENDER_PERSON, SENDER_PARENT, SENDER_RUNTIME, SENDER_AGENT = "person", "parent", "runtime", "agent"


def is_from_agent(message: Any) -> bool:
    """True for a user message no person wrote: a parent agent's or another agent's, or the result of work the loop
    had started."""
    metadata = message.get("metadata") if isinstance(message, dict) else getattr(message, "metadata", None)
    joined = (metadata or {}).get(INBOX_METADATA_KEY)
    return isinstance(joined, dict) and joined.get("sender") in (SENDER_PARENT, SENDER_RUNTIME, SENDER_AGENT)


def speaker(message: Any) -> str:
    """Who a user or assistant message is from, as a transcript written for a model names them."""
    role = message.get("role") if isinstance(message, dict) else getattr(message, "role", None)
    if role != "user":
        return "Assistant"
    return "Another agent" if is_from_agent(message) else "User"


def is_inbox_message(message: Any) -> bool:
    """True for a message that joined a running turn, as opposed to the one that started it."""
    return INBOX_METADATA_KEY in (getattr(message, "metadata", None) or {})


def inbox_key(message: Any) -> Any:
    """What tells one message that joined a turn from another: its id.

    A reply the loop kept when it went on has no id: when the loop kept it, with its role and text.
    """
    about = (getattr(message, "metadata", None) or {}).get(INBOX_METADATA_KEY) or {}
    return about.get("message_id") or (about.get("at"), message.role, message.content)


class TextPart(BaseModel):
    """Provider-agnostic text content part."""

    type: Literal["text"] = "text"
    text: str = Field(description="Text content for the model")


class MediaPart(BaseModel):
    """
    Provider-agnostic media content part.

    This generalizes multimodal parts beyond images (audio/video/files) while remaining compatible with
    the artifact-based injection model.

    Notes:
    - Prefer `artifact_id` for internal artifact storage/retrieval (tenant/principal scoped).
    - `url`/`base64_data` are supported for interoperability and local providers, but may be policy-restricted.
    - Provider-specific knobs (e.g., image detail) are optional and only interpreted when applicable.
"""

    type: Literal["media"] = "media"
    media_type: Literal["image", "audio", "video", "file"] = Field(
        description="High-level media category for rendering (image|audio|video|file)."
    )
    mime_type: str = Field(description="MIME type for the media (e.g. image/png, audio/wav).")
    artifact_id: Optional[str] = Field(default=None, description="Artifact ID containing the media bytes.")
    url: Optional[str] = Field(default=None, description="Remote URL for the media (provider-dependent).")
    base64_data: Optional[str] = Field(default=None, description="Inline base64-encoded media (provider-dependent).")
    # Rendering hint (primarily relevant for images today)
    detail: Optional[Literal["low", "high", "auto"]] = Field(
        default=None,
        description="Optional fidelity/cost hint. Intended for images; providers may ignore for other media.",
    )
    filename: Optional[str] = Field(
        default=None,
        description="The file's name as the person sees it, when the media is a file handed to them.",
    )

    @staticmethod
    def media_type_for(mime_type: str) -> Literal["image", "audio", "video", "file"]:
        """The media category a MIME type renders as: image, audio or video by its prefix, else file."""
        prefix = (mime_type or "").lower().split("/", 1)[0]
        return prefix if prefix in ("image", "audio", "video") else "file"  # type: ignore[return-value]

    @classmethod
    def for_artifact(cls, artifact_id: str, mime_type: str, *, filename: Optional[str] = None) -> "MediaPart":
        """An artifact-backed part, its media type read from ``mime_type``."""
        return cls(media_type=cls.media_type_for(mime_type), mime_type=mime_type, artifact_id=artifact_id,
                   filename=filename)


# Discriminated union-like type alias (Pydantic v2 can validate unions by matching fields).
ContentPart = Union[TextPart, MediaPart]


# ================================================================================================
# Request Context (Identity + Isolation + Budgets)
# ================================================================================================

class RequestContext(BaseModel):
    """
    Request-scoped context for model calls.

    This is intentionally separate from model settings:
    - model_settings: temperature, max_tokens, json mode, etc.
    - request_context: identity/isolation/budgets required to safely fetch artifacts and render multimodal inputs.

    Tracing fields are optional and used for observability/debugging.
    """

    # Identity / tenancy
    tenant_id: Optional[str] = Field(default=None, description="Tenant identifier for multi-tenancy isolation")
    principal_id: Optional[str] = Field(default=None, description="Principal/user identifier for access control")
    project_id: Optional[str] = Field(default=None, description="The project inside the organization the command runs in")
    conversation_id: Optional[str] = Field(
        default=None,
        description=(
            "Conversation/session identifier. Used for observability and for provider cache routing "
            "(e.g. xAI prompt_cache_key)."
        ),
    )

    # Tracing / observability (optional, for debugging and log correlation)
    task_id: Optional[str] = Field(default=None, description="Current task identifier for tracing")
    command_id: Optional[str] = Field(default=None, description="Current command identifier for tracing")
    parent_command_id: Optional[str] = Field(default=None, description="Parent command ID for chained commands")
    trace_id: Optional[str] = Field(default=None, description="Distributed trace ID for cross-service correlation")

    # Routing / policy (ADR-0064)
    model_profile_name: Optional[str] = Field(
        default=None,
        description=(
            'Optional tenant-scoped ModelProfile name used for adapter routing and policy overrides. When set, model_inference/model_stream will prefer this over the global Config.model_profile_name.'
        ),
    )

    # Isolation / security (mirrors DistributedCommandContext semantics, but model-layer friendly)
    tenant_isolation_required: bool = Field(default=True, description="Require tenant isolation for artifact/tool access")
    worker_security_level: str = Field(default="standard", description="Worker security level (standard|high|isolated)")

    # Multimodal rendering policy/budgets (ADR-0062)
    enable_multimodal: bool = Field(default=False, description="Enable multimodal rendering when content_parts are present")
    max_images: int = Field(default=8, ge=0, description="Max images to include in a single model request")
    max_image_bytes: int = Field(default=20 * 1024 * 1024, ge=0, description="Max bytes per image to inline for vision models")


class Principal(BaseModel):
    id: str
    roles: List[str] = Field(default_factory=list)
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None  # the project inside the organization the request works in
    display_name: Optional[str] = None
    email: Optional[str] = None
    claims: Dict[str, Any] = Field(default_factory=dict)


class Response(BaseModel):
    content: str
    model: Optional[str] = None
    stop_reason: Optional[str] = None
    usage_tokens_input: Optional[int] = None
    usage_tokens_output: Optional[int] = None
    raw: Optional[Dict[str, Any]] = None


# ================================================================================================
# Canonical LLM Protocol Types (ADR-0064)
# ================================================================================================

class StopReason(str, Enum):
    """Canonical stop reasons."""

    NATURAL_STOP = "natural_stop"
    LENGTH_LIMIT = "length_limit"
    TOOL_CALLS = "tool_calls"
    STOP_SEQUENCE = "stop_sequence"
    SAFETY_FILTER = "safety_filter"
    ERROR = "error"


class FallbackPolicy(str, Enum):
    """Structured output fallback policy."""

    RETRY_WITH_STRONGER_INSTRUCTIONS = "retry_with_stronger_instructions"
    REPAIR_AND_VALIDATE = "repair_and_validate"
    FAIL = "fail"


# The stack's default chat model: Config's ``model_provider`` / ``model_name`` and the fallback when a turn names
# no model. Claude Haiku 5.5 had the memory evaluation's best pass rate at the lowest cost and latency.
DEFAULT_MODEL_PROVIDER = "anthropic"
DEFAULT_MODEL_NAME = "claude-haiku-5-5"


# Canonical reasoning-effort vocabulary (ADR-0064), ordered cheapest to deepest.
#
# Providers accept different subsets of this ladder, so adapters own the mapping
# onto provider values rather than passing the canonical value through blindly.
# ``none`` asks for no reasoning; a provider without it degrades to its cheapest rung.
# Verified against live APIs / provider docs (2026-07-27; OpenAI ``none`` 2026-10-23):
#   anthropic  low|medium|high|xhigh|max   (Opus 5 caps at high when thinking is disabled)
#   openai     low|medium|high|xhigh       (+ max on gpt-5.6 / gpt-6 Responses; else clamp to xhigh;
#                                           + none on gpt-5.1 and later, gpt-6-luna and gpt-6.1-terra)
#   xai        low|medium|high|xhigh       (no max)
#   meta       minimal|low|medium|high|xhigh  (no none/max; thinking-off → minimal)
#   deepseek   high|max                    (low/medium collapse up to high)
#   moonshot   low|high|max on K3 (medium→low, xhigh→high)
ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]

REASONING_EFFORT_LADDER: Tuple[ReasoningEffort, ...] = ("none", "low", "medium", "high", "xhigh", "max")


def normalize_reasoning_effort(
    value: Any,
    *,
    default: ReasoningEffort = "medium",
    supported: Optional[Iterable[str]] = None,
) -> ReasoningEffort:
    """
    Coerce an arbitrary value to a canonical effort, optionally clamped to a subset.

    Unrecognized values fall back to ``default`` rather than raising, because effort
    reaches adapters from unvalidated request-context overrides. When ``supported``
    is given, the result is the highest supported rung at or below the request, so a
    provider that lacks the top of the ladder degrades instead of erroring.
    """
    effort = value.strip().lower() if isinstance(value, str) else ""
    if effort not in REASONING_EFFORT_LADDER:
        effort = default
    if supported is None:
        return cast(ReasoningEffort, effort)

    allowed = [rung for rung in REASONING_EFFORT_LADDER if rung in set(supported)]
    if not allowed:
        return cast(ReasoningEffort, effort)
    if effort in allowed:
        return cast(ReasoningEffort, effort)
    requested_index = REASONING_EFFORT_LADDER.index(cast(ReasoningEffort, effort))
    at_or_below = [r for r in allowed if REASONING_EFFORT_LADDER.index(r) <= requested_index]
    return cast(ReasoningEffort, at_or_below[-1] if at_or_below else allowed[0])


class OutputContract(BaseModel):
    """Canonical structured output contract."""

    format: Literal["text", "json"] = Field(
        default="text",
        description="Requested output format. A contract that gives a json_schema and no format is json.",
    )
    json_schema: Optional[Dict[str, Any]] = Field(default=None, description="JSON Schema of a json reply.")
    strict: bool = Field(default=False, description="Request strict schema enforcement when supported.")
    fallback_policy: FallbackPolicy = Field(
        default=FallbackPolicy.REPAIR_AND_VALIDATE,
        description="Fallback behavior on schema validation failure.",
    )

    @model_validator(mode="after")
    def _schema_means_json(self) -> "OutputContract":
        """A schema given without a format asks for JSON: every provider drops one on a text contract."""
        if self.json_schema is not None and "format" not in self.model_fields_set:
            self.format = "json"
        return self


class ToolCallRequest(BaseModel):
    """Model requests tool execution (canonical)."""

    call_id: str = Field(..., description="Stable correlation ID for the tool call.")
    tool_name: str = Field(..., description="Tool name (registry name or namespaced provider built-in).")
    arguments_json: str = Field(..., description="Raw JSON string of tool arguments.")
    arguments: Optional[Dict[str, Any]] = Field(default=None, description="Parsed arguments (best-effort).")
    arguments_artifact_id: Optional[str] = Field(
        default=None,
        description=(
            'When set, arguments_json in storage is an offload preview; hydrate the full unmodified JSON from ArtifactStore before provider replay.'
        ),
    )
    tool_call_group_id: Optional[str] = Field(
        default=None,
        description="Optional grouping ID for batched/parallel tool calls (best-effort; provider-dependent).",
    )
    tool_call_index: Optional[int] = Field(
        default=None,
        description="Optional index within a group for stable ordering (best-effort; provider-dependent).",
    )
    kind: Optional[str] = Field(
        default=None,
        description="Tool call kind: None for normal, 'provider' for provider-executed builtins.",
    )
    thought_signature: Optional[str] = Field(
        default=None,
        description=(
            "Provider thought signature bound to this call (e.g. Gemini thought_signature, "
            "base64url-encoded); must be replayed with the function call on later turns."
        ),
    )


Message.model_rebuild()


class ToolCallResult(BaseModel):
    """System provides tool execution result back to the model (canonical)."""

    call_id: str = Field(..., description="Must match the request call_id.")
    tool_name: str = Field(..., description="Tool name (must match the tool call request).")
    output: Any = Field(..., description="JSON-serializable tool output (or string).")
    is_error: bool = Field(default=False, description="Whether the tool execution failed.")
    error_type: Optional[str] = Field(default=None, description="Short error type string when is_error=true.")
    error_message: Optional[str] = Field(default=None, description="Human-readable error message when is_error=true.")
    tool_call_group_id: Optional[str] = Field(
        default=None,
        description="Optional grouping ID for batched/parallel tool calls (best-effort; provider-dependent).",
    )
    tool_call_index: Optional[int] = Field(
        default=None,
        description="Optional index within a group for stable ordering (best-effort; provider-dependent).",
    )


class CanonicalToolSchema(BaseModel):
    """Canonical tool schema (JSON Schema) that exporters map to provider formats."""

    name: str = Field(..., description="Tool name.")
    description: str = Field(default="", description="Tool description.")
    json_schema: Dict[str, Any] = Field(..., description="JSON Schema describing tool arguments.")
    strict: bool = Field(default=False, description="Hint: strict schema adherence preferred when supported.")


def tool_schema_name(schema: Any) -> str:
    """Read the tool name off a CanonicalToolSchema or canonical-like dict.

    Accepts:
    - ``CanonicalToolSchema`` (ADR-0064) — reads ``.name``
    - canonical dict — reads ``["name"]``

    Provider ``function.name`` dicts are not a schema shape (ADR-0137).

    Returns ``""`` when no name can be read, so callers can filter with a plain
    truthiness check. Callers wanting a display placeholder should apply their own
    (e.g. ``tool_schema_name(s) or "unnamed"``).

    The ``isinstance`` guards are deliberate: a bare ``getattr`` + ``str()`` turns a
    ``None`` name into the literal ``"None"`` and a ``Mock`` into its repr, both of
    which read as valid tool names downstream.
    """
    name = getattr(schema, "name", None)
    if isinstance(name, str):
        return name.strip()
    if isinstance(schema, dict) and isinstance(schema.get("name"), str):
        return schema["name"].strip()
    return ""


class LLMUsage(BaseModel):
    """
    Canonical usage envelope for LLM inference.

    This defines the minimal usage metrics we track across all providers.
    All fields are optional since not all providers report all metrics.

    Minimal Required Fields (adapters SHOULD populate when available):
    - prompt_tokens: Input/prompt token count
    - output_tokens: Output/completion token count

    Standard Optional Fields (populate when provider supports):
    - total_tokens: Sum of prompt + output (convenience)
    - cache_read_tokens: Tokens read from cache (Anthropic, future OpenAI)
    - cache_creation_tokens: Tokens written to cache
    - cache_creation_1h_tokens: The part of cache_creation_tokens written to a 1-hour cache
    - reasoning_tokens: Internal reasoning tokens (OpenAI o1/o3, Anthropic thinking)
    - tool_time_ms: Time spent on tool execution (orchestration-level)

    Provider-Specific Fields:
    - provider_metadata: Dict for any provider-specific metrics not in canonical fields
"""

    # Core token counts (minimal required)
    prompt_tokens: Optional[int] = Field(default=None, description="Prompt/input tokens (if available).")
    output_tokens: Optional[int] = Field(default=None, description="Output tokens (if available).")
    total_tokens: Optional[int] = Field(default=None, description="Total tokens (if available).")

    # Cache metrics (Anthropic prompt caching, future OpenAI)
    cache_read_tokens: Optional[int] = Field(default=None, description="Tokens read from prompt cache.")
    cache_creation_tokens: Optional[int] = Field(default=None, description="Tokens written to prompt cache.")
    cache_creation_1h_tokens: Optional[int] = Field(
        default=None,
        description="Of cache_creation_tokens, those written to a 1-hour cache (the rest use the "
        "provider's default lifetime). Unset when the provider does not split writes by lifetime.",
    )

    # Reasoning/thinking metrics (OpenAI o1/o3, Anthropic extended thinking)
    reasoning_tokens: Optional[int] = Field(default=None, description="Internal reasoning/thinking tokens.")

    # Tool execution timing (orchestration-level, not provider-reported)
    tool_time_ms: Optional[int] = Field(
        default=None,
        description="Time spent on tool execution in milliseconds (orchestration-tracked, not provider-reported).",
    )

    # Provider-specific spillover
    provider_metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Provider-specific usage metadata not covered by canonical fields.",
    )


class CitationSpan(BaseModel):
    """Character span in output_text that a citation supports (best-effort, provider-dependent)."""

    start: int = Field(..., description="Start character offset in the final rendered output_text.")
    end: int = Field(..., description="End character offset in the final rendered output_text.")


class Citation(BaseModel):
    """Provider-agnostic citation/annotation envelope (optional; provider-dependent)."""

    source_type: Literal["web", "document", "tool", "other"] = Field(
        ..., description="High-level citation source category."
    )
    title: Optional[str] = Field(default=None, description="Human-friendly source title (if available).")
    url: Optional[str] = Field(default=None, description="Source URL (if available).")
    source_id: Optional[str] = Field(default=None, description="Provider/source identifier (file id, doc id, etc.).")
    snippets: Optional[List[str]] = Field(
        default=None, description="Short supporting excerpts/snippets (if available)."
    )
    spans: Optional[List[CitationSpan]] = Field(
        default=None, description="Optional character spans in output_text that this citation supports."
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default=None, description="Provider-specific citation fields (kept out of prompts)."
    )


class TextDeltaEvent(BaseModel):
    type: Literal["text_delta"] = "text_delta"
    text: str = Field(..., description="Incremental text delta.")


class ToolCallDeltaEvent(BaseModel):
    type: Literal["tool_call_delta"] = "tool_call_delta"
    call_id: str = Field(..., description="Correlation ID for the tool call.")
    tool_name: Optional[str] = Field(default=None, description="Tool name (may be omitted in delta events).")
    arguments_delta: Optional[str] = Field(default=None, description="Incremental arguments JSON delta (provider-dependent).")


class ToolCallCompleteEvent(BaseModel):
    type: Literal["tool_call_complete"] = "tool_call_complete"
    call_id: str = Field(..., description="Correlation ID for the tool call.")
    tool_name: str = Field(..., description="Tool name.")
    arguments_json: str = Field(..., description="Completed raw JSON arguments string.")
    kind: Optional[str] = Field(
        default=None,
        description="Tool call kind: None for normal, 'provider' for provider-executed builtins.",
    )
    thought_signature: Optional[str] = Field(
        default=None,
        description=(
            "Provider thought signature bound to this call (e.g. Gemini thought_signature, "
            "base64url-encoded); must be replayed with the function call on later turns."
        ),
    )


class ToolUseEvent(BaseModel):
    type: Literal["tool_use"] = "tool_use"
    kind: Literal["provider", "motet", "mcp", "workflow"] = Field(
        ..., description="Origin/type of tool invocation."
    )
    tool_name: str = Field(..., description="Canonical tool name.")
    tool_call_id: Optional[str] = Field(default=None, description="Tool call correlation ID (if available).")
    status: Optional[str] = Field(default=None, description="Tool status if available (started/success/error).")
    metadata: Optional[Dict[str, Any]] = Field(
        default=None, description="Raw event details for observability."
    )


class StopEvent(BaseModel):
    type: Literal["stop"] = "stop"
    reason: StopReason = Field(..., description="Canonical stop reason.")


class UsageEvent(BaseModel):
    type: Literal["usage"] = "usage"
    usage: LLMUsage


class ErrorEvent(BaseModel):
    """A stream's terminal error. A provider's refusal also carries its code, status and retry hint."""

    type: Literal["error"] = "error"
    error_type: str = Field(..., description="Short error type identifier.")
    message: str = Field(..., description="Error message.")
    code: Optional[str] = Field(
        default=None, description="Provider error code (provider_billing, provider_rate_limited, ...) when a provider refused the call."
    )
    provider: Optional[str] = Field(default=None, description="Provider that refused the call.")
    status_code: Optional[int] = Field(default=None, description="The provider's HTTP status, when it answered.")
    retryable: Optional[bool] = Field(default=None, description="Whether the same request may succeed later.")
    request_id: Optional[str] = Field(default=None, description="The provider's request id, for its support.")


class CitationsEvent(BaseModel):
    type: Literal["citations"] = "citations"
    citations: List[Citation] = Field(..., description="Citations/annotations for the response (best-effort).")


class ThinkingEvent(BaseModel):
    """
    Canonical event for model reasoning/thinking traces.

    Some providers expose internal reasoning before the final response:
    - Anthropic: 'thinking' content blocks (beta)
    - OpenAI: reasoning tokens in o1/o3 models
    - Gemini: thinking models (2.5+)

    This event allows unified streaming and logging of reasoning traces
    without provider-specific handling in orchestration.
"""

    type: Literal["thinking"] = "thinking"
    text: str = Field(..., description="Incremental or complete reasoning text.")
    is_complete: bool = Field(
        default=False,
        description="True if this is the final/complete thinking block (vs streaming delta).",
    )
    # ADR-0064 R10: Opaque provider reasoning payload for stateless multi-turn replay
    # (e.g. OpenAI Responses encrypted reasoning items). Attached on the final event
    # (is_complete=True) so orchestration can persist it on Message.reasoning_blocks.
    blocks: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Opaque provider reasoning blocks for multi-turn replay (adapter-specific; not user-visible).",
    )


LLMStreamEvent = Union[
    TextDeltaEvent,
    ToolCallDeltaEvent,
    ToolCallCompleteEvent,
    ToolUseEvent,
    CitationsEvent,
    ThinkingEvent,
    StopEvent,
    UsageEvent,
    ErrorEvent,
]


OutputItem = Union[TextPart, MediaPart, ToolCallRequest]
TranscriptItem = Union[Message, ToolCallRequest, ToolCallResult]


# Message metadata ``content_kind`` values for skill text in model context.
# The token budget never trims either kind.
AGENT_SKILL_CONTENT_KIND = "agent_skill"
AGENT_SKILL_CATALOG_CONTENT_KIND = "agent_skill_catalog"


class SkillRef(BaseModel):
    """
    Canonical record for one skill applied on a turn.

    Populated by orchestration for observability; adapters treat as opaque until Path B.
"""

    model_config = cast(ConfigDict, {"ser_json_exclude_none": True})

    skill_id: str = Field(..., description="Canonical id, {namespace}.{skill_slug} for a bundle skill.")
    name: Optional[str] = Field(default=None, description="SKILL.md frontmatter name (slug).")
    bundle_id: Optional[str] = Field(default=None, description="Source bundle manifest name when from a bundle.")
    bundle_version: Optional[str] = Field(
        default=None,
        description="Deploy version / content fingerprint for the bundle install on this worker.",
    )
    content_fingerprint: Optional[str] = Field(
        default=None,
        description="Hash of injected instruction material; not sent to the LLM as a field.",
    )
    source: Optional[str] = Field(default=None, description="Discovery source, e.g. bundle | global | core.")
    path_b: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Reserved for provider-native skill metadata under Path B.",
    )


class LLMRequest(BaseModel):
    """Provider-agnostic request envelope for adapters."""

    messages: List[Message] = Field(..., description="Canonical conversation messages.")
    tools: Optional[List[CanonicalToolSchema]] = Field(default=None, description="Canonical tool schemas.")
    output_contract: Optional[OutputContract] = Field(default=None, description="Optional structured output contract.")
    model_settings: Optional[Dict[str, Any]] = Field(default=None, description="Provider/model tuning params.")
    request_context: Optional[RequestContext] = Field(default=None, description="Request-scoped identity/isolation/budgets.")
    skill_refs: Optional[List[SkillRef]] = Field(
        default=None,
        description="Skills orchestration applied this call (observability only; adapters do not reinterpret).",
    )


class LLMResponse(BaseModel):
    """Provider-agnostic response envelope for adapters."""

    output_text: Optional[str] = Field(default=None, description="Convenience flattened text output (best-effort).")
    output_items: List[OutputItem] = Field(default_factory=list, description="Canonical output items.")
    citations: Optional[List[Citation]] = Field(default=None, description="Optional citations/annotations (best-effort).")
    stop_reason: StopReason = Field(..., description="Canonical stop reason.")
    usage: Optional[LLMUsage] = Field(default=None, description="Best-effort usage envelope.")
    raw_provider_metadata: Optional[Dict[str, Any]] = Field(default=None, description="Provider-specific metadata for debugging.")
    # ADR-0064 R10: Reasoning for persistence and multi-turn replay
    reasoning_content: Optional[str] = Field(default=None, description="Reasoning text from this turn (e.g. Moonshot).")
    reasoning_blocks: Optional[List[Dict[str, Any]]] = Field(default=None, description="Opaque reasoning blocks (e.g. Anthropic).")


# ================================================================================================
# Image Generation (ADR-0113)
# ================================================================================================

class ImageGenerationRequest(BaseModel):
    """
    Provider-agnostic image-generation request.

    This is a deliberately separate call shape from LLMRequest: image generation is a
    text(+image)->image operation, not a chat completion. Adapters translate this to the
    provider's images endpoint (e.g. OpenAI /v1/images, xAI /v1/images, Gemini/Imagen).
"""

    prompt: str = Field(..., description="Text prompt describing the image to generate.")
    n: int = Field(default=1, ge=1, le=10, description="Number of images to generate.")
    size: Optional[str] = Field(
        default=None,
        description="Requested size as WIDTHxHEIGHT or 'auto' (provider-dependent, e.g. '1024x1024').",
    )
    quality: Optional[str] = Field(default=None, description="Rendering quality: 'low', 'medium', 'high' or 'auto' on every image model; gpt-image-2.6 also takes 'xhigh' and 'max'.")
    complexity: Optional[str] = Field(
        default=None,
        description="How much the model plans the image before drawing it ('low', 'medium' or 'high'), where the model supports it.",
    )
    background: Optional[str] = Field(default=None, description="Provider-specific background hint (e.g. 'transparent').")
    input_images: Optional[List[MediaPart]] = Field(
        default=None,
        description="Optional source images for edit/variation operations.",
    )
    model_settings: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Provider/model tuning params (provider, model_name, response_format, etc.).",
    )
    request_context: Optional[RequestContext] = Field(
        default=None,
        description="Request-scoped identity/isolation used to fetch input-image artifacts.",
    )


class GeneratedImage(BaseModel):
    """A single generated image returned by an adapter."""

    mime_type: str = Field(default="image/png", description="MIME type of the generated image bytes.")
    base64_data: Optional[str] = Field(default=None, description="Base64-encoded image bytes (no data-URI prefix).")
    url: Optional[str] = Field(default=None, description="Temporary URL to the image (provider-dependent).")
    revised_prompt: Optional[str] = Field(default=None, description="Provider-revised prompt, when supplied.")


class ImageGenerationResponse(BaseModel):
    """Provider-agnostic image-generation response envelope."""

    images: List[GeneratedImage] = Field(default_factory=list, description="Generated images (bytes or URLs).")
    model: Optional[str] = Field(default=None, description="Resolved provider model id used for generation.")
    usage: Optional[LLMUsage] = Field(default=None, description="Best-effort usage envelope (provider-dependent).")
    raw_provider_metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Provider-specific metadata for debugging.",
    )


class Tool(BaseModel):
    name: str
    description: str = ""
    parameters: Dict[str, Any] = Field(default_factory=dict)


class FactKind(str, Enum):
    """What a fact is about: a preference, the person's profile, a standing instruction, a plan, an event, or knowledge."""

    PREFERENCE = "preference"
    PROFILE = "profile"
    INSTRUCTION = "instruction"
    PLAN = "plan"
    EVENT = "event"
    KNOWLEDGE = "knowledge"


class FactSource(str, Enum):
    """Where a fact came from.

    ``user_stated`` (the person said it or asked to remember it),
    ``user_confirmed`` (the person confirmed an inferred fact), ``admin``
    (an organization admin wrote it in Manage) are injected as true.
    ``inferred`` (the agent or code concluded it) and ``tool_result`` (taken
    from a tool's output) are offered with their status. ``bundle`` is a
    project fact a bundle wrote (``FactRecord.bundle_id`` names it), set by
    the runtime from the calling bundle and offered as that bundle's claim.
    """

    USER_STATED = "user_stated"
    USER_CONFIRMED = "user_confirmed"
    ADMIN = "admin"
    TOOL_RESULT = "tool_result"
    INFERRED = "inferred"
    BUNDLE = "bundle"


class FactSensitivity(str, Enum):
    """Whether a fact falls in a sensitive category (health, financial accounts, government ids, credentials)."""

    NORMAL = "normal"
    SENSITIVE = "sensitive"


class SensitiveCategory(str, Enum):
    """The categories memory does not store by default: health, financial accounts, government ids, credentials."""

    HEALTH = "health"
    FINANCIAL_ACCOUNT = "financial_account"
    GOVERNMENT_ID = "government_id"
    CREDENTIAL = "credential"


class FactEvidence(BaseModel):
    """Where a fact was learned: the conversation, the turn and the words, when known."""

    conversation_id: Optional[str] = Field(default=None, description="Conversation the fact was learned in")
    turn_id: Optional[str] = Field(default=None, description="Turn (task id) the fact was learned in")
    span: Optional[str] = Field(default=None, description="The words the fact was taken from, quoted")


class FactRecord(BaseModel):
    """A fact's provenance and validity, sealed with its memory row.

    A fact is current while ``valid_to`` and ``superseded_by`` are unset and
    it is not held. A newer fact about the same ``subject`` supersedes it:
    the old fact keeps its text and gets ``valid_to`` and ``superseded_by``;
    the new one lists it in ``supersedes``. A fact background extraction
    found to contradict a current fact is held (``conflicts_with``) until
    the person confirms or forgets it. A bundle's project fact waiting for
    an admin's approval is held too (``pending_review``).
    """

    kind: FactKind = Field(default=FactKind.KNOWLEDGE, description="What the fact is about")
    source: FactSource = Field(..., description="Where the fact came from")
    subject: Optional[str] = Field(
        default=None,
        description="What the fact is about, normalized (e.g. 'home city'); a newer fact with the same subject supersedes it",
    )
    entities: List[str] = Field(default_factory=list, description="Normalized names the fact mentions")
    evidence: Optional[FactEvidence] = Field(default=None, description="Where the fact was learned")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0, description="How sure the writer was, 0 to 1")
    valid_from: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc), description="When the fact became true"
    )
    valid_to: Optional[datetime] = Field(default=None, description="When the fact stopped being true")
    superseded_by: Optional[str] = Field(default=None, description="Id of the fact that replaced this one")
    supersedes: List[str] = Field(default_factory=list, description="Ids of the facts this one replaced")
    sensitivity: FactSensitivity = Field(default=FactSensitivity.NORMAL, description="Sensitive category or not")
    sensitive_category: Optional[SensitiveCategory] = Field(
        default=None, description="Which sensitive category, when an organization lets memory keep one"
    )
    conflicts_with: List[str] = Field(
        default_factory=list,
        description=(
            "Ids of the current facts this one contradicts. A fact with conflicts is held for the person's "
            "review: never injected or recalled until confirmed (it then supersedes them) or forgotten"
        ),
    )
    pending_review: bool = Field(
        default=False,
        description=(
            "A bundle's project fact waiting for an admin's approval: held, never injected or recalled until "
            "approved (it then becomes current) or rejected (it is deleted)"
        ),
    )
    bundle_id: Optional[str] = Field(
        default=None,
        description="The bundle that wrote a project fact (source bundle), set by the runtime from the caller",
    )
    created_by: str = Field(default="", description="What wrote the fact (a tool, command, route or migration)")
    pinned: bool = Field(default=False, description="Injected into every turn, within the pinned budget")
    pinned_explicitly: bool = Field(
        default=False,
        description=(
            "Pinned because a person or an admin asked, not for its kind: injected before automatic pins. "
            "False for an automatic pin (a stated, confirmed or admin profile fact)"
        ),
    )
    safety_critical: bool = Field(
        default=False,
        description=(
            "An allergy, or a dietary restriction kept for a health or religious reason: pinned when written, "
            "and injected before other pinned facts"
        ),
    )
    updated_at: Optional[datetime] = Field(default=None, description="Last change to the fact's fields")

    @property
    def current(self) -> bool:
        """True while the fact has not been superseded or ended and is not held for review."""
        return (self.valid_to is None and self.superseded_by is None and not self.conflicts_with
                and not self.pending_review)

    @property
    def held(self) -> bool:
        """True for a fact held for review: it contradicts a current fact, or waits for an admin's approval."""
        return (bool(self.conflicts_with) or self.pending_review) and self.valid_to is None and self.superseded_by is None

    @property
    def trusted(self) -> bool:
        """True for sources that are injected as true about a person."""
        return self.source in (FactSource.USER_STATED, FactSource.USER_CONFIRMED, FactSource.ADMIN)

    @property
    def standing_pin(self) -> bool:
        """True for a current pinned fact from a trusted source: every turn of its owner gets it as pinned."""
        return self.current and self.pinned and self.trusted

    @property
    def standing_instruction(self) -> bool:
        """True for a current instruction from a trusted source: every turn of its owner gets it."""
        return self.kind == FactKind.INSTRUCTION and self.current and self.trusted


class MemoryItem(BaseModel):
    """
    Memory item with multi-tenant and multi-project isolation.

    Supports hierarchical scoping for proper data isolation across:
    - Multiple tenants (organizations)
    - Multiple projects within a tenant
    - Multiple principals (users) within a tenant
    - Multiple conversations/tasks within a session

    A row in principal or global scope that is not an episode is a fact and
    carries ``fact`` (kind, source, validity). Every other row has none.
"""
    id: str
    type: str
    content: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    tags: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    
    # Multi-tenant / multi-project isolation (ADR-0027)
    project_id: Optional[str] = Field(
        default=None, 
        description="The project inside the organization that owns the memory"
    )
    tenant_id: Optional[str] = Field(
        default=None, 
        description="Tenant/organization ID for multi-tenancy isolation"
    )
    principal_id: Optional[str] = Field(
        default=None, 
        description="User/principal ID for user-scoped memories"
    )
    conversation_id: Optional[str] = Field(
        default=None, 
        description="Conversation/session ID for conversation-scoped memories"
    )
    
    # Memory scoping (ADR-0027)
    scope_type: Optional[str] = Field(
        default="conversation",
        description="Memory scope: conversation, task, principal, global"
    )
    scope_id: Optional[str] = Field(
        default=None,
        description="ID for scoped memory (conversation_id, task_id, principal_id, etc.)"
    )
    fact: Optional[FactRecord] = Field(
        default=None,
        description="The fact record (kind, source, validity) of a principal- or global-scope row",
    )


def serialize_memory_items(items: Any) -> List[Dict[str, Any]]:
    """JSON-safe dicts from MemoryItem models or already-serialized rows."""
    out: List[Dict[str, Any]] = []
    for item in items or []:
        if hasattr(item, "model_dump"):
            try:
                dumped = item.model_dump(mode="json")
            except TypeError:
                dumped = item.model_dump()
            if isinstance(dumped, dict):
                out.append(dumped)
        elif isinstance(item, dict):
            out.append(item)
    return out


class AgentCapability(str, Enum):
    reasoning = "reasoning"
    tools = "tools"
    memory = "memory"
    planning = "planning"


class ModelProvider(str, Enum):
    mock = "mock"
    openai = "openai"
    anthropic = "anthropic"


class PoolType(str, Enum):
    """
    Worker pool types for distributed command execution.

    Used as hints for routing commands to optimal worker pools.
    Commands work on ALL pool types - this is just a performance preference.
"""
    HIGH_CONCURRENCY = "high_concurrency"  # asyncio/threads (50-100+ concurrent I/O)
    PROCESS = "process"  # fork pool (process isolation, CPU-heavy)


class MemoryScopeType(str, Enum):
    """
    Memory scope types for access patterns and retention policies.

    Scope types define HOW memories are accessed and retained, not isolation boundaries.
    Project/tenant/principal isolation is handled automatically via MemoryItem fields:
    - project_id: Isolates memories across the projects inside an organization
    - tenant_id: Isolates memories across organizations/customers
    - principal_id: Isolates memories across users within a tenant

    Scope Type Definitions:
    - GLOBAL: Tenant-wide shared knowledge (within the current project)
    Accessible to all users/conversations in this tenant+project
    Example: "Company policy: vacation requests require 2 weeks notice"

    - PRINCIPAL: User-specific memories that follow the user across conversations
    Example: "User prefers concise responses", "User's timezone: PST"

    - CONVERSATION: Conversation-specific ephemeral context
    Cleaned up after conversation ends
    Example: "User is asking about project Alpha", "Current topic: pricing"

    - TASK: Task-specific ephemeral memories
    Cleaned up after task completion
    Example: "Processing batch job #123", "Current step: validation"

    - COLLECTIVE: Cross-worker validated insights
    Promoted through consensus mechanism
    Example: "Best practices for error handling", "Common user patterns"

    - BACKGROUND: Autonomous thinking from background processes
    Generated by scheduled reflection tasks
    Example: "Pattern detected: users struggle with onboarding step 3"

    Access Hierarchy (broadest to narrowest):
    GLOBAL (tenant-wide, project-specific)
    ↓
    PRINCIPAL (user-specific within tenant+project)
    ↓
    CONVERSATION (conversation-specific)
    ↓
    TASK (task-specific ephemeral)

    Note: COLLECTIVE and BACKGROUND can exist at any level depending on their source.

    Each scope type has different retention policies and access patterns.
"""
    GLOBAL = "global"                    # Tenant-wide shared knowledge (project-specific)
    PRINCIPAL = "principal"              # User-specific memories
    CONVERSATION = "conversation"        # Conversation-specific ephemeral
    TASK = "task"                       # Task-specific ephemeral
    COLLECTIVE = "collective"            # Cross-worker validated insights
    BACKGROUND = "background"            # Autonomous thinking memories


__all__ = [
    "INBOX_METADATA_KEY",
    "TOOL_ARTIFACT_KEY",
    "SENDER_AGENT",
    "SENDER_PARENT",
    "SENDER_PERSON",
    "SENDER_RUNTIME",
    "inbox_key",
    "is_from_agent",
    "is_inbox_message",
    "speaker",
    "Role",
    "Message",
    "ContentPart",
    "TextPart",
    "MediaPart",
    "Response",
    "Tool",
    # ADR-0064 canonical protocol types
    "StopReason",
    "FallbackPolicy",
    "OutputContract",
    "ToolCallRequest",
    "ToolCallResult",
    "CanonicalToolSchema",
    "tool_schema_name",
    "LLMUsage",
    "CitationSpan",
    "Citation",
    "CitationsEvent",
    "ThinkingEvent",
    "ToolUseEvent",
    "LLMStreamEvent",
    "OutputItem",
    "TranscriptItem",
    "SkillRef",
    "LLMRequest",
    "LLMResponse",
    # ADR-0113 image generation types
    "ImageGenerationRequest",
    "GeneratedImage",
    "ImageGenerationResponse",
    "MemoryItem",
    "serialize_memory_items",
    "AgentCapability",
    "ModelProvider",
    "PoolType",
    "MemoryScopeType",
]


# Generic protocol for registries that index by two-part string keys.
# Invariant: T appears in both parameter and return positions (register/build/get).
T = TypeVar("T")


class BaseRegistry(Protocol[T]):
    def register(self, key1: str, key2: str, factory: Callable[..., T], **metadata: Any) -> None: ...

    def build(self, key1: str, key2: str, **kwargs: Any) -> T: ...

    def get(self, key1: str, key2: str) -> Optional[Callable[..., T]]: ...

    def list(self, key1_filter: Optional[str] = None) -> List[Tuple[str, str]]: ...

    def supports(self, key1: str, key2: str) -> bool: ...


__all__.append("BaseRegistry")

# Export identity types
__all__.extend(["Principal"])


