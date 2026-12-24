"""
Motet - Distributed Model Commands

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-23

Description:
    Distributed model inference command system for the Motet distributed framework.
    Provides unified distributed commands for model inference, streaming, and embeddings
    through distributed workers. Includes model settings management, provider support,
    high-concurrency worker optimization, native function calling support,
    finish_reason extraction for stopping condition detection, and unified task-level
    streaming pattern. Adapter citations (OpenAI, Grok, DeepSeek, …) are
    forwarded on inference and stream results so ``core.web_search`` can keep
    the native LLM path.

    Provider-run tools: a request made for a tenant carries the provider's
    own tools only where its organization allows them
    (``motet.core.oversight.provider_tools``, denied by default) and its
    tool policy allows them by name; the calls the provider ran are then
    handed to the organization's oversight after the response (recorded,
    checked flag only). Denied, the agent searches with ``core.web_search``,
    which runs through ``core.tool_execution`` and asks for the provider's
    search itself by naming the unified schema in its own request. A
    tenantless request keeps the provider's search when the policy enables it.

    Request context:
    - Multimodal rendering requires request-scoped identity/isolation context to safely fetch artifacts.
    - This is carried via `request_context` (tenant/principal/project, budgets), kept separate from
    `model_settings` (temperature/max_tokens/etc.).

    Image generation:
    - ``image_generation`` draws from a prompt, or edits the images named in
    ``input_image_artifact_ids`` (the adapter reads them as the requesting person);
    each stored image's metadata names its sources and the result lists them as
    ``edited_from``.

    Output limits:
    - When request/profile omit max_tokens, effective settings fill from
    ModelSpec.max_output_tokens so adapters do not invent a magic 8000.

Dependencies:
    - os: Environment variable management
    - time: Timestamp and performance tracking
    - typing: Type hints and annotations
    - motet.core.tools.portal_http: provider image URL downloads await
      httpx.AsyncClient on a command portal
    - Distributed command system
    - Model inference and streaming
    - motet.core.audit.events: ``note_model`` puts the resolved model on the call's audit row

Usage:
    from motet.core.commands.builtin.model import model_inference, model_stream
    from motet.core.commands.command_data_classes import ModelInferenceData, ModelStreamData
    from motet.core.types import Message, RequestContext
    
    # Model inference (decorator-based distributed command)
    result = motet.do(
        model_inference,
        data=ModelInferenceData(
            messages=[Message(role="user", content="Hello")],
            model_settings={"provider": "openai", "model_name": "gpt-6-luna", "temperature": 0.7},
            request_context=RequestContext(tenant_id="acme", principal_id="user-123"),
        ),
    )
    
    # Model inference with native function calling
    result = motet.do(
        model_inference,
        data=ModelInferenceData(
            messages=[Message(role="user", content="What's the weather?")],
            model_settings={"provider": "openai", "model_name": "gpt-4o"},
            tools=[{"type": "function", "function": {...}}],
            request_context=RequestContext(tenant_id="acme", principal_id="user-123"),
        ),
    )
    
    # Model streaming (writes tokens to Redis stream via motet.stream_token inside the command)
    result = motet.do(
        model_stream,
        data=ModelStreamData(
            messages=[Message(role="user", content="Hello")],
            stream_key="task:task-123:response",
            model_settings={"provider": "openai", "model_name": "gpt-6-luna", "temperature": 0.2},
            request_context=RequestContext(tenant_id="acme", principal_id="user-123"),
        ),
    )

Notes:
    - ``core.model_stream`` and ``core.model_inference`` are labelled
      ``MODEL_CALL_ACTIVITY`` ("Calling the model"): a client's activity view
      shows a row while each call runs. While the model writes a tool call,
      the first named argument fragment of each call updates that row with
      the tool's canonical name (``Preparing core.code_shell``).
    - Supports multiple model providers (OpenAI, Anthropic, etc.)
    - Includes model inference, streaming, and embedding operations
    - Provides high-concurrency worker optimization for model operations
    - Supports model settings management and provider configuration
    - Includes comprehensive error handling and retry logic
    - Integrates with distributed worker routing by component
    - Supports both synchronous and streaming model operations
    - Native function calling support for tool discovery
    - Outbound, tool names become wire form (``core__tools_search``) both as
      names and where tool or parameter descriptions or an authored system
      prompt (``AUTHORED_PROMPT_KEY``) mention a known tool; quoted names stay
      as written (argument values), and other message text is data
    - Citations from any adapter are included on inference and stream results
    - Every provider key comes from ``motet.core.models.provider_keys``
      (principal → tenant → platform); a 401 or 403 on a tenant's own key
      fails the call with ``ProviderKeyRejected`` and is never retried on
      the platform's key
    - A provider's refusal fails the command with ``ProviderError``
      (``motet.core.models.adapters.provider_errors``): plain fields only
      (code such as ``provider_billing`` / ``provider_rate_limited``,
      status, the provider's message, request id, ``retryable``), logged as
      ``model_provider_error``. The SDK exception, which holds its HTTP
      request and response, never reaches the error envelope
    - ``model_stream`` checks its task's cancel scopes at most every 0.5 s
      while tokens arrive; on a cancel it closes the provider stream and
      returns ``finish_reason="cancelled"`` with what was streamed so far
      and, since the provider's usage event never arrives, an estimated
      usage (about four characters per token, ``usage_estimated=True``) so
      the spend record does not read zero for tokens the provider billed
    - ``model_inference``, ``model_stream`` and ``image_generation`` note the
      provider and model they resolved (``motet.core.audit.events.note_model``)
      as soon as it is known and again once the adapter is chosen, so the
      call's audit row names them even when the provider refuses it
    - ``model_stream`` returns ``thinking_ms``: the time from the request to
      the end of thinking (the first thinking-complete event, or the first
      text or tool call after thinking), display only and None when the call
      did not think. The thinking frame that ends thinking carries the same
      ``thinking_ms``
    - Once a model call resolves its model, its activity row carries it
      (``model``, ``note_activity_model``), and ``model_stream`` returns that
      row as ``model_call`` (step, label, status, duration, model) so the
      turn can store the steps a client saw
"""


import time
import json
import base64
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple, TYPE_CHECKING

import structlog

from motet import motet

from motet.core.audit.events import note_model
from motet.core.commands.decorator import get_motet_context
from motet.core.commands.command_data_classes import (
    EmbeddingData,
    ImageGenerationData,
    ModelInferenceData,
    ModelListData,
    ModelStreamData,
    ProviderKeyCheckData,
)
from motet.core.commands.open_to import OpenTo
from motet.core.types import Message, RequestContext, tool_schema_name
from motet.core.models.adapters.provider_builtin_tools import (
    tool_canonical_to_wire,
    tool_names_in_text_to_wire,
)
from motet.core.tools.portal_http import portal_request

if TYPE_CHECKING:
    from motet.core.models.provider_keys import ResolvedProviderKey
    from motet.core.types import CanonicalToolSchema, StopReason


@dataclass
class StreamEventResult:
    """Result of processing a single stream event."""
    should_break: bool = False
    tokens_streamed: int = 0
    final_content: str = ""
    # The reply already shows text: a blank line goes out before this call's first visible text.
    new_paragraph: bool = False
    tool_calls_canonical: Optional[List[Dict[str, Any]]] = None
    citations: Optional[List[Dict[str, Any]]] = None
    finish_reason: str = "stop"
    reasoning_delta: str = ""
    # ADR-0064 R10: Opaque provider reasoning blocks from the final ThinkingEvent
    # (e.g. OpenAI encrypted reasoning items) for stateless multi-turn replay.
    reasoning_blocks: Optional[List[Dict[str, Any]]] = None
    # Tools the provider ran itself, reported as tool-use events (raw item as arguments).
    provider_tool_uses: Optional[List[Dict[str, Any]]] = None
    # Tool calls whose first named argument fragment updated the model call's activity row.
    activity_tool_calls: set = field(default_factory=set)
    # Monotonic times for thinking_ms: when the request went out, the last
    # thinking event, and when thinking ended (its complete event, or the
    # first text or tool call after it).
    call_started_at: Optional[float] = None
    thinking_last_at: Optional[float] = None
    thinking_ended_at: Optional[float] = None

    @property
    def thinking_ms(self) -> Optional[int]:
        """How long this call thought, from the request to the end of thinking, or None.

        A model thinks before its first thinking text arrives (a summarized
        trace comes in one burst at the end), so the time runs from the
        request, not from the first thinking event.
        """
        end = self.thinking_ended_at or self.thinking_last_at
        if end is None:
            return None
        start = self.call_started_at if self.call_started_at is not None else end
        return max(0, round((end - start) * 1000))



logger = structlog.get_logger(__name__)

#: The model commands' row in a client's activity view (``activity`` frames).
MODEL_CALL_ACTIVITY = "Calling the model"


def _model_call_row(motet: Any, model_name: Any, started: float) -> Dict[str, Any]:
    """A finished model call's activity row (step, label, status, time, model) for the turn's stored steps."""
    from motet.core.commands.activity import loop_round

    row: Dict[str, Any] = {
        "label": MODEL_CALL_ACTIVITY,
        "status": "done",
        "duration_ms": round((time.monotonic() - started) * 1000),
    }
    step = loop_round(motet)
    if step is not None:
        row["step"] = step
    if model_name:
        row["model"] = str(model_name)
    return row


def _note_model_call(motet: Any, model_name: Any, stream_key: Optional[str]) -> None:
    """Put the model this call resolved on its activity row."""
    from motet.core.commands.activity import note_activity_model

    note_activity_model(motet, MODEL_CALL_ACTIVITY, model_name, stream_key=stream_key)


def _raise_if_provider_error(
    exc: BaseException,
    *,
    provider: Any,
    model_name: Any,
    provider_key: Optional["ResolvedProviderKey"],
    operation: str,
) -> None:
    """Raise a failed provider call as plain data: ``ProviderKeyRejected`` or ``ProviderError``.

    A provider SDK's exception holds its HTTP request and response; it
    never reaches the command's error envelope. Returns only when ``exc``
    is not a provider's error (the caller re-raises it).
    """
    from motet.core.models.adapters.provider_errors import provider_error_from
    from motet.core.models.provider_keys import raise_if_key_rejected

    raise_if_key_rejected(exc, provider_key)
    mapped = provider_error_from(exc, str(provider or ""))
    if mapped is None:
        return
    logger.warning("model_provider_error", operation=operation, model=str(model_name or ""), **mapped.details())
    if mapped is exc:
        return
    raise mapped from exc


# ================================================================================================
# ADR-0062: Multimodal request context augmentation (provider-agnostic trigger)
# ================================================================================================

def _has_image_content_parts(messages: List[Message]) -> bool:
    """
    Detect whether any message contains an image part in `content_parts`.

    Notes:
        - We intentionally avoid importing image-specific classes here to keep this command layer lightweight.
        - This works with both typed parts (Pydantic models with `.type`) and dict-shaped parts.
    """
    for m in messages:
        parts = getattr(m, "content_parts", None) or []
        for p in parts:
            p_type = getattr(p, "type", None)
            if p_type is None and isinstance(p, dict):
                p_type = p.get("type")
            # ADR-0064: MediaPart generalization
            if p_type == "media":
                media_type = getattr(p, "media_type", None)
                if media_type is None and isinstance(p, dict):
                    media_type = p.get("media_type")
                if media_type == "image":
                    return True
    return False


def _tool_names_from(tools: Optional[List[Any]]) -> List[str]:
    """Extract tool names from canonical schemas or dicts for observability.

    Used to report the agent tools actually forwarded to the model, which the
    provider built-in ``tools``/``tools_enabled`` flags do not capture (those are
    provider-native built-ins only; prompt-injected local tools read as false).
    """
    return [name for name in (tool_schema_name(t) for t in tools or []) if name]


def _tools_to_canonical(
    tools: Optional[List[Any]],
    *,
    strict: bool = True,
) -> Optional[List["CanonicalToolSchema"]]:
    """Accept CanonicalToolSchema or canonical-like ``{name, json_schema}`` dicts (ADR-0137).

    Provider shapes (Chat Completions ``function.name``, Responses ``type=function``,
    Anthropic ``input_schema``) are rejected. Adapters own those wires.
    """

    if not tools:
        return None

    from motet.core.types import CanonicalToolSchema

    out: List[CanonicalToolSchema] = []
    for t in tools:
        if isinstance(t, CanonicalToolSchema):
            out.append(t)
            continue
        if not isinstance(t, dict):
            if strict:
                raise ValueError(
                    f"Non-dict tool schema is not allowed in strict_canonical_tools mode: {type(t).__name__}"
                )
            continue

        if isinstance(t.get("name"), str) and isinstance(t.get("json_schema"), dict):
            out.append(
                CanonicalToolSchema(
                    name=t["name"],
                    description=t.get("description") or "",
                    json_schema=t["json_schema"],
                )
            )
            continue

        if strict:
            raise ValueError(
                "Unrecognized tool schema dict in strict_canonical_tools mode. "
                f"Pass CanonicalToolSchema or {{name, json_schema}}. Keys={sorted(list(t.keys()))}"
            )

    return out or None


def _citations_payload(llm_resp: Any) -> Optional[List[Dict[str, Any]]]:
    """Serialize adapter citations for the command result (any Responses host)."""
    citations = getattr(llm_resp, "citations", None) or []
    if not citations:
        return None
    return [c.model_dump() for c in citations]


def _stop_reason_to_finish_reason(stop_reason: "StopReason") -> str:
    """Map canonical StopReason to the OpenAI-style ``finish_reason`` string in model results."""

    from motet.core.types import StopReason as CanonicalStopReason

    if stop_reason == CanonicalStopReason.TOOL_CALLS:
        return "tool_calls"
    if stop_reason == CanonicalStopReason.LENGTH_LIMIT:
        return "length"
    if stop_reason == CanonicalStopReason.SAFETY_FILTER:
        return "content_filter"
    if stop_reason == CanonicalStopReason.STOP_SEQUENCE:
        return "stop"
    return "stop"


def _build_request_context_for_multimodal(
    *,
    motet: Any,
    messages: List[Message],
    provider: Optional[str],
    model_name: Optional[str],
    request_context: Optional[RequestContext],
) -> Optional[RequestContext]:
    """
    Build/augment request_context for multimodal rendering (ADR-0062).

    Args:
        motet: MotetContext for identity/tracing extraction.
        messages: List of messages to check for image content parts.
        provider: Model provider name (e.g., "openai").
        model_name: Model name (e.g., "gpt-4o").
        request_context: Existing RequestContext or None.

    Returns:
        A typed RequestContext with multimodal enabled and identity populated,
        or the original request_context if multimodal is not applicable.

    Notes:
        - This keeps `model_settings` model-only (temperature, max_tokens, etc.).
        - Identity/isolation/budgets live in RequestContext and are consumed by providers/renderers.
    """
    from motet.core.types import RequestContext

    if not provider or not model_name:
        return request_context

    if not _has_image_content_parts(messages):
        return request_context

    # Only auto-enable when the chosen model supports vision.
    try:
        from motet.core.models.specs import CAP_VISION
        from motet.core.models.registry import model_supports

        if not model_supports(provider, model_name, CAP_VISION):
            return request_context
    except Exception as e:
        # Vision check is optional; fail-safe without multimodal
        logger.warning("vision_capability_check_failed", error=str(e), error_type=type(e).__name__)
        return request_context

    # Build update dict with identity, tracing, isolation, and multimodal budgets
    updates: Dict[str, Any] = {}

    # Identity / tenancy (fail-closed in provider if missing)
    if not (request_context and request_context.tenant_id):
        updates["tenant_id"] = getattr(motet, "tenant_id", None)
    if not (request_context and request_context.principal_id):
        updates["principal_id"] = getattr(motet, "principal_id", None)
    if not (request_context and request_context.project_id):
        updates["project_id"] = getattr(motet, "project_id", None)
    if not (request_context and request_context.conversation_id):
        updates["conversation_id"] = getattr(motet, "conversation_id", None)

    # Tracing / observability
    if not (request_context and request_context.task_id):
        updates["task_id"] = getattr(motet, "task_id", None)
    if not (request_context and request_context.command_id):
        updates["command_id"] = getattr(motet, "command_id", None)
    try:
        dctx = getattr(motet, "distributed_context", None)
        if dctx is not None:
            if not (request_context and request_context.parent_command_id):
                updates["parent_command_id"] = getattr(dctx, "parent_command_id", None)
            if not (request_context and request_context.trace_id):
                updates["trace_id"] = getattr(dctx, "trace_id", None)
            # Isolation semantics
            if not (request_context and request_context.tenant_isolation_required is not True):
                updates["tenant_isolation_required"] = bool(getattr(dctx, "tenant_isolation_required", True))
            if not (request_context and request_context.worker_security_level != "standard"):
                updates["worker_security_level"] = getattr(dctx, "worker_security_level", "standard")
    except Exception as e:
        # Best-effort distributed-context enrichment; skip if motet/dctx raises
        logger.warning("distributed_context_enrichment_failed", error=str(e), error_type=type(e).__name__)

    # Multimodal enable + budgets
    updates["enable_multimodal"] = True
    if not (request_context and request_context.max_images != 8):
        updates["max_images"] = 8
    if (provider or "").strip().lower() == "openai":
        if not (request_context and request_context.max_image_bytes != 20 * 1024 * 1024):
            updates["max_image_bytes"] = 20 * 1024 * 1024

    # Create new or augment existing RequestContext
    if request_context is None:
        return RequestContext(**updates)
    else:
        return request_context.model_copy(update=updates)


def _ensure_request_context_identity(
    *,
    motet: Any,
    request_context: Optional[RequestContext],
) -> Optional[RequestContext]:
    """
    Ensure request_context includes identity/isolation/tracing fields from MotetContext.

    Why:
        - ADR-0064 ModelProfiles are tenant-scoped and require a tenant_id to load from Redis.
        - Many call-sites omit request_context for non-multimodal requests; without this, profile routing/policy is skipped
          and we fall back to ModelSpec (observed via adapter_selection_source="model_spec").

    Notes:
        - This does NOT enable multimodal; that is handled separately by _build_request_context_for_multimodal.
        - We only fill missing fields; we do not overwrite explicitly provided request_context values.
    """

    from motet.core.types import RequestContext as _RequestContext

    updates: Dict[str, Any] = {}

    # Identity / tenancy
    if not (request_context and request_context.tenant_id):
        updates["tenant_id"] = getattr(motet, "tenant_id", None)
    if not (request_context and request_context.principal_id):
        updates["principal_id"] = getattr(motet, "principal_id", None)
    if not (request_context and request_context.project_id):
        updates["project_id"] = getattr(motet, "project_id", None)
    if not (request_context and request_context.conversation_id):
        updates["conversation_id"] = getattr(motet, "conversation_id", None)

    # Tracing / correlation
    if not (request_context and request_context.task_id):
        updates["task_id"] = getattr(motet, "task_id", None)
    if not (request_context and request_context.command_id):
        updates["command_id"] = getattr(motet, "command_id", None)
    try:
        dctx = getattr(motet, "distributed_context", None)
        if dctx is not None:
            if not (request_context and request_context.parent_command_id):
                updates["parent_command_id"] = getattr(dctx, "parent_command_id", None)
            if not (request_context and request_context.trace_id):
                updates["trace_id"] = getattr(dctx, "trace_id", None)
            if request_context is None:
                updates["tenant_isolation_required"] = bool(getattr(dctx, "tenant_isolation_required", True))
                updates["worker_security_level"] = getattr(dctx, "worker_security_level", "standard")
    except Exception as e:
        # Best-effort distributed-context enrichment; skip if motet/dctx raises
        logger.warning("distributed_context_identity_enrichment_failed", error=str(e), error_type=type(e).__name__)

    # Nothing to do
    if not any(v is not None for v in updates.values()):
        return request_context

    if request_context is None:
        return _RequestContext(**updates)
    return request_context.model_copy(update=updates)


def _apply_model_profile_name(
    *,
    motet: Any,
    request_context: Optional[RequestContext],
    cfg: Any,
) -> Optional[RequestContext]:
    """
    Apply ADR-0064 ModelProfile selection to request_context.

    Precedence:
        1) Explicit request_context.model_profile_name (per-call)
        2) Distributed command metadata hint: motet.metadata["model_profile_name"] (propagates across sub-commands)
        3) Scheduled-default profile when running under a schedule (cfg.scheduled_model_profile_name)
        4) Otherwise: no-op (global cfg.model_profile_name will be used as fallback)
    """

    # If explicitly set on request_context, honor it.
    rc_name = str(getattr(request_context, "model_profile_name", "") or "").strip() if request_context else ""
    if rc_name:
        return request_context

    # Metadata hint from parent commands (e.g., agent_turn, schedule command).
    meta = getattr(motet, "metadata", None)
    if isinstance(meta, dict):
        hinted = str(meta.get("model_profile_name") or "").strip()
        if hinted:
            if request_context is None:
                return RequestContext(model_profile_name=hinted)
            return request_context.model_copy(update={"model_profile_name": hinted})

    # Scheduled-default (policy)
    dctx = getattr(motet, "distributed_context", None)
    is_scheduled = False
    try:
        if dctx is not None:
            # Best-effort: schedule_type/schedule_name are set by the scheduling system.
            is_scheduled = bool(getattr(dctx, "schedule_type", None) or getattr(dctx, "schedule_name", None))
    except Exception as e:
        # Best-effort; treat as not scheduled if dctx access fails
        logger.warning("schedule_detection_failed", error=str(e), error_type=type(e).__name__)
        is_scheduled = False

    if is_scheduled:
        scheduled_profile = str(getattr(cfg, "scheduled_model_profile_name", "") or "").strip()
        if scheduled_profile:
            if request_context is None:
                return RequestContext(model_profile_name=scheduled_profile)
            return request_context.model_copy(update={"model_profile_name": scheduled_profile})

    return request_context


def _resolve_provider_key(*, motet: Any, provider: Optional[str]) -> Optional["ResolvedProviderKey"]:
    """The key this command's call to ``provider`` uses (principal → tenant → platform); None for local providers.

    Raises ``ProviderKeyRefused`` when there is none the call may use. The
    value is never logged.
    """
    from motet.core.models.provider_keys import provider_requires_api_key, resolve_provider_key

    if not provider or not provider_requires_api_key(provider):
        return None
    from motet.core.commands.context.core import runtime_vault_client
    from motet.core.commands.utils import require_context_identity

    # The command's own tenant and principal, as motet.vault binds them.
    require_context_identity(motet, operation="model provider credentials")
    key = resolve_provider_key(
        tenant_id=getattr(motet, "tenant_id", None),
        principal_id=getattr(motet, "principal_id", None),
        project_id=getattr(motet, "project_id", None),
        provider=provider,
        vault_client=runtime_vault_client(motet),
    )
    if key.key_source.value != "platform":
        # Its SDK clients go when the tenant's key row changes.
        from motet.core.models.adapters.async_sdk import note_key_owner
        from motet.core.models.provider_keys import KNOWN_PROVIDERS

        row = provider if provider in KNOWN_PROVIDERS else "_endpoints"
        note_key_owner(key.api_key, f"{getattr(motet, 'tenant_id', '')}:{row}")
    return key


def _normalize_adapter_credentials(
    provider: str,
    key: Optional["ResolvedProviderKey"],
    spec: Optional[Any] = None,
) -> Dict[str, Any]:
    """
    Credentials for adapter consumption.

    The key is carried under both 'api_key' and '{provider}_api_key'; adapters read either.
    The endpoint is the tenant key's ``base_url`` when it sets one, else the
    ModelSpec's (the same model served by different hosts via different
    specs), else the provider's environment default.

    Args:
        provider: The provider name (openai, anthropic, moonshot, etc.)
        key: The resolved provider key, or None for a provider that needs none
        spec: Optional ModelSpec

    Returns:
        Credentials dict with both generic and provider-specific key names
    """
    out: Dict[str, Any] = key.adapter_credentials() if key is not None else {}
    base_url = out.get("base_url")
    if base_url is None and spec is not None and getattr(spec, "base_url", None):
        base_url = spec.base_url
    if base_url:
        out["base_url"] = base_url
    return out


def _load_route_override_if_enabled(
    *,
    provider: str,
    model_name: str,
    request_context: Optional[RequestContext],
    cfg: Any,
) -> Any:
    """
    Best-effort load of ModelProfile route override for (tenant_id, profile_name).

    Returns:
        A ModelRouteOverride (or None) from `motet.core.models.profiles.resolve_route_override`.
    """
    if not bool(getattr(cfg, "enable_model_profiles", False)):
        return None
    if not bool(getattr(request_context, "tenant_id", None)):
        return None

    from motet.core.models.profiles import load_model_profile_sync, resolve_route_override

    profile = load_model_profile_sync(
        tenant_id=str(getattr(request_context, "tenant_id") or ""),
        profile_name=str(
            str(getattr(request_context, "model_profile_name", "") or "").strip()
            or getattr(cfg, "model_profile_name", "default")
        ),
    )
    return resolve_route_override(profile, provider=provider, model_name=model_name)


def _require_endpoint_model(provider: str, model_name: str, spec: Any, selection: Any) -> None:
    """A model endpoint serves only the models it declares, over its own protocol; say why otherwise."""
    from motet.core.models.adapters import adapter_registry

    if not provider or not adapter_registry.is_endpoint(provider):
        return
    if spec is None:
        from motet.core.models.endpoint_store import resolve_endpoint_call
        from motet.core.models.registry import command_tenant

        resolve_endpoint_call(provider, command_tenant())  # raises when there is no such endpoint to use
        raise ValueError(f"The model endpoint {provider!r} has no model {model_name!r}.")
    if selection.adapter_name not in spec.supported_adapters:
        raise ValueError(f"The model endpoint {provider!r} is called over {spec.default_adapter} only.")


def _select_adapter_and_effective_model_settings(
    *,
    provider: str,
    model_name: str,
    model_settings: Dict[str, Any],
    request_context: Optional[RequestContext],
    cfg: Any,
) -> Any:
    """
    Apply ADR-0064 adapter routing precedence:
    request override -> model profile -> ModelSpec -> env default.

    Returns:
        (selection, effective_model_settings, route_override)
    """
    from motet.core.models.adapters.routing import select_adapter_name
    from motet.core.models.registry import get_model_spec

    spec = get_model_spec(provider, model_name)
    route_override = _load_route_override_if_enabled(
        provider=provider,
        model_name=model_name,
        request_context=request_context,
        cfg=cfg,
    )

    # Merge default model_settings (spec/profile) below request model_settings (request wins).
    effective_model_settings: Dict[str, Any] = dict(getattr(spec, "default_model_settings", None) or {})
    if route_override is not None:
        effective_model_settings.update(getattr(route_override, "model_settings", None) or {})
    effective_model_settings.update(model_settings or {})

    # Resolve model_name from ModelSpec so alias registry keys (e.g. "claude-opus-4.8")
    # are mapped to the real API model name (e.g. "claude-opus-4-8").
    if spec and spec.name:
        effective_model_settings["model_name"] = spec.name

    # When callers omit max_tokens (common for Cursor / OpenAI-compat), use the
    # ModelSpec capacity ceiling instead of leaving adapters to invent 8000.
    from motet.core.models.output_limits import apply_max_tokens_from_spec

    apply_max_tokens_from_spec(effective_model_settings, spec)

    # ADR-0064: Only request reasoning when caller explicitly sets enable_thinking=True (e.g. from chat UI).
    # Do NOT auto-enable for reasoning-capable models; otherwise every model call (analysis, discovery, etc.)
    # would request reasoning and the API would return it even when the user turned thinking off.
    #
    # Guard: if enable_thinking=True but the model spec lacks CAP_REASONING, strip it before it reaches
    # the adapter. Without this, models like claude-3-5-sonnet-latest (no CAP_REASONING) get
    # thinking: {enabled} sent to the API, which returns a 400 and silently kills the stream.
    if effective_model_settings.get("enable_thinking"):
        from motet.core.models.specs import CAP_REASONING
        if spec is None:
            # Model not in registry — no capability info available. Strip thinking to avoid a
            # 400 from providers that don't support it (e.g. claude-3-5-sonnet-latest).
            logger.warning(
                "enable_thinking_stripped_model_not_in_registry",
                provider=provider,
                model_name=model_name,
                note="Register the model with CAP_REASONING in specs.py to enable thinking.",
            )
            effective_model_settings["enable_thinking"] = False
        elif CAP_REASONING not in (spec.capabilities or set()):
            logger.warning(
                "enable_thinking_stripped_model_lacks_reasoning_capability",
                provider=provider,
                model_name=model_name,
                spec_name=spec.name,
                note="Set enable_thinking=True only with models that have CAP_REASONING (e.g. claude-sonnet-4, claude-opus-4, kimi-k2.6, kimi-k3).",
            )
            effective_model_settings["enable_thinking"] = False

    profile_override_obj: Optional[Dict[str, Any]] = None
    if route_override is not None and getattr(route_override, "adapter", None):
        profile_override_obj = {"adapter": getattr(route_override, "adapter")}

    selection = select_adapter_name(
        provider=provider,
        model_name=model_name,
        model_settings=effective_model_settings,
        profile_override=profile_override_obj,
    )
    _require_endpoint_model(provider, model_name, spec, selection)
    return selection, effective_model_settings, route_override, spec


def _resolve_provider_and_model(
    cfg: Any,
    provider: Optional[str],
    model_name: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """
    Resolve provider/model_name with Config defaults for partially specified settings.

    Args:
        cfg: Config instance with provider defaults.
        provider: Explicit provider (optional).
        model_name: Explicit model name (optional).

    Returns:
        (provider, model_name) after applying defaults.
    """
    if not provider and model_name:
        provider = "openai"
    if provider and not model_name:
        if provider == "openai":
            model_name = cfg.openai_model_name or cfg.model_name
        elif provider == "anthropic":
            model_name = cfg.anthropic_model_name or cfg.model_name
        elif provider == "gemini":
            model_name = cfg.gemini_model_name or cfg.model_name
        elif provider == "mock":
            model_name = "mock-small"
        else:
            model_name = cfg.model_name
    if not provider and not model_name:
        provider = cfg.model_provider
        if provider == "openai":
            model_name = cfg.openai_model_name or cfg.model_name
        elif provider == "anthropic":
            model_name = cfg.anthropic_model_name or cfg.model_name
        elif provider == "gemini":
            model_name = cfg.gemini_model_name or cfg.model_name
        elif provider == "mock":
            model_name = "mock-small"
        else:
            model_name = cfg.model_name
    # MOTET_MODEL_PROVIDER=mock with an OpenAI leftover model_name is a common
    # test misconfig; coerce to the registered mock ModelSpec id.
    if provider == "mock" and model_name:
        name = str(model_name).strip()
        if not name or name.startswith("gpt-") or name.startswith("o1") or name.startswith("o3"):
            model_name = "mock-small"
    return provider, model_name


def _resolve_image_provider_and_model(
    cfg: Any,
    provider: Optional[str],
    model_name: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """
    Resolve provider/model for image generation (ADR-0113).

    Unlike _resolve_provider_and_model (which defaults to the text chat model), this defaults
    to the configured image model (cfg.image_model_provider / cfg.image_model_name). The default
    text model cannot generate images, so callers that omit model_settings (e.g. the
    core.image_generation tool) must resolve to an image-capable model instead.

    Args:
        cfg: Config instance with image-model defaults.
        provider: Explicit provider (optional).
        model_name: Explicit model name (optional).

    Returns:
        (provider, model_name) after applying image-model defaults.
    """
    if not provider and not model_name:
        return cfg.image_model_provider, cfg.image_model_name
    if provider and not model_name:
        # Provider given without a model: use the configured image model only when the
        # provider matches; otherwise leave model unset so the caller fails fast.
        if provider == cfg.image_model_provider:
            return provider, cfg.image_model_name
        return provider, None
    if model_name and not provider:
        return cfg.image_model_provider, model_name
    return provider, model_name


def _resolve_builtin_tools_policy(
    *,
    provider: str,
    cfg: Any,
    route_override: Any,
    adapter: Any,
    adapter_name: str,
    model_name: str,
    spec: Any,
    request_enable_tools: Optional[bool] = None,
) -> Any:
    """
    Determine provider-native built-in tool policy (profile overrides env), then capability-gate.

    Returns:
        (builtin_tool_schemas, builtin_tool_names, tools_configured)
    """
    profile_enable: Optional[bool] = getattr(route_override, "tools_enabled", None) if route_override else None
    profile_allow: Optional[List[str]] = getattr(route_override, "tool_allowlist", None) if route_override else None
    profile_deny: Optional[List[str]] = getattr(route_override, "tool_denylist", None) if route_override else None

    if request_enable_tools is not None:
        effective_enable = bool(request_enable_tools)
    else:
        effective_enable = profile_enable if profile_enable is not None else bool(getattr(cfg, "enable_tools", False))
    tools_configured = bool(getattr(cfg, "enable_tools", False)) or (
        profile_enable is not None or profile_allow is not None or profile_deny is not None
    )

    allowlist_csv = (
        ",".join([s.strip() for s in (profile_allow or []) if isinstance(s, str) and s.strip()])
        if profile_allow is not None
        else getattr(cfg, "tool_allowlist", None)
    )
    denylist_csv = (
        ",".join([s.strip() for s in (profile_deny or []) if isinstance(s, str) and s.strip()])
        if profile_deny is not None
        else getattr(cfg, "tool_denylist", None)
    )

    builtin_tool_names: List[str] = []

    if effective_enable:
        caps = adapter.capabilities(model=model_name)
        if bool(getattr(caps, "supports_builtin_tools", False)):
            from motet.core.models.adapters.provider_builtin_tools import get_provider_builtin_tool_names

            # Get enabled provider builtin tool names (policy-filtered)
            enabled_names = get_provider_builtin_tool_names(
                provider=str(provider or ""),
                allowlist_csv=allowlist_csv,
                denylist_csv=denylist_csv,
            )
            
            # Capability-gate built-ins by ModelSpec.supported_builtin_tools (if present).
            supported = getattr(spec, "supported_builtin_tools", None)
            if isinstance(supported, list):
                supported_set = set(str(x) for x in supported)
                enabled_names = [n for n in enabled_names if n in supported_set]
            
            builtin_tool_names = sorted(enabled_names)

    # Return empty schemas list - actual schemas are built in _apply_builtin_tools
    return [], builtin_tool_names, tools_configured


def _oversight_scope(motet: Any, request_context: Any) -> Dict[str, Optional[str]]:
    """The tenant, project and agent the organization's provider-tool setting is read for."""
    from motet.core.oversight.oversight_agent import oversight_agent_id

    return {
        "tenant_id": getattr(request_context, "tenant_id", None) or getattr(motet, "tenant_id", None),
        "project_id": getattr(request_context, "project_id", None) or getattr(motet, "project_id", None),
        "agent_id": oversight_agent_id(motet) if motet is not None else None,
    }


def _observe_provider_tools(motet: Any, provider: str, attached: bool, tool_calls: Optional[List[Dict[str, Any]]],
                            tool_uses: Optional[List[Dict[str, Any]]],
                            citations: Optional[List[Dict[str, Any]]]) -> None:
    """Hand the calls the provider ran (on tools Motet attached) to the organization's oversight; never raises.

    A call's policy name is ``<provider>.<tool>`` (``anthropic.web_search``), the name rules use.
    """
    if not attached or not getattr(motet, "tenant_id", None):
        return
    from motet.core.oversight.provider_tools import observe_provider_tools, provider_calls_from

    calls = provider_calls_from(tool_calls or [], tool_uses or [])
    for call in calls:
        if "." not in call["tool_name"]:
            call["tool_name"] = f"{provider}.{call['tool_name']}"
    if calls:
        observe_provider_tools(motet, calls, citations)


def _apply_builtin_tools(
    *,
    provider: str,
    model_name: str,
    canonical_tools: Optional[List[Any]],
    cfg: Any,
    route_override: Any,
    adapter: Any,
    adapter_name: str,
    spec: Any,
    request_enable_tools: Optional[bool] = None,
    request_tools_explicitly_empty: bool = False,
    tenant_id: Optional[str] = None,
    project_id: Optional[str] = None,
    agent_id: Optional[str] = None,
) -> tuple[List[Any], bool, List[str], bool]:
    # `tools=[]` (as opposed to tools=None) is a caller's explicit "no tools"
    # declaration — e.g. the adaptive no-tools fast path. Merging provider
    # built-ins (server-side web_search) would silently re-arm tools AND bill
    # the tool definition (~2.5k prompt tokens on Anthropic) on every call.
    if request_tools_explicitly_empty:
        return [], False, [], False

    _, builtin_tool_names, tools_configured = _resolve_builtin_tools_policy(
        provider=provider,
        cfg=cfg,
        route_override=route_override,
        adapter=adapter,
        adapter_name=adapter_name,
        model_name=model_name,
        spec=spec,
        request_enable_tools=request_enable_tools,
    )
    tools_enabled = False
    tools: List[str] = []
    merged_tools = list(canonical_tools or [])
    if tenant_id and builtin_tool_names:
        # The organization decides whether a request may carry the provider's own tools (denied by default:
        # its agents then use Motet's tools, which run through every gate); allowed ones still pass the tool
        # policy by name.
        from motet.core.oversight.provider_tools import allowed_provider_tools

        allowed = allowed_provider_tools(tenant_id, project_id, agent_id, builtin_tool_names)
        if len(allowed) < len(builtin_tool_names):
            logger.debug("provider_builtin_tools_withheld", provider=provider, model=model_name, tenant_id=tenant_id,
                         withheld=sorted(set(builtin_tool_names) - set(allowed)))
        builtin_tool_names = allowed

    # Unified web_search (ADR-0064): one canonical "web_search" when any provider has built-in web search
    has_web_search_builtin = any(str(name).endswith(".web_search") for name in builtin_tool_names)
    if has_web_search_builtin:
        # Remove any existing web_search tools to avoid duplicates
        merged_tools = [
            t
            for t in merged_tools
            if getattr(t, "name", None) != "web_search"
            and not str(getattr(t, "name", "")).startswith("mcp.web-search.")
        ]
        # Add unified web_search schema (adapters map this to their wire format)
        from motet.core.models.adapters.provider_builtin_tools import get_unified_web_search_schema
        merged_tools.append(get_unified_web_search_schema())
        tools_enabled = True
        tools = ["web_search"]
        logger.info(
            "enabled_builtin_tools",
            provider=provider,
            model=model_name,
            builtin_tools=tools,
            note="Provider web_search enabled via unified schema (ADR-0064).",
        )
    
    return merged_tools, tools_enabled, tools, tools_configured


def _apply_wire_names_to_request(
    tools: Optional[List["CanonicalToolSchema"]],
    messages: Optional[List["Message"]],
) -> Tuple[Optional[List["CanonicalToolSchema"]], Optional[List["Message"]]]:
    """Tools and messages as the provider receives them: every tool name in wire form."""
    is_tool = _known_tool_name_predicate(tools or [])
    return (
        _apply_wire_names(tools, is_tool),
        _apply_wire_names_to_messages(messages, is_tool),
    )


def _apply_wire_names(
    tools: Optional[List["CanonicalToolSchema"]],
    is_tool: Optional[Callable[[str], bool]] = None,
) -> Optional[List["CanonicalToolSchema"]]:
    """
    Apply wire-format name transformation to all namespaced tool names before they are sent to any
    provider adapter.

    Any canonical dotted name (mcp.server.tool, core.tool_name, bundle_id.tool_name) is converted
    to the double-underscore wire format so all provider adapters receive provider-safe names and
    need no naming logic of their own. Tool names written in the tool and parameter
    descriptions are converted the same way, so the model reads the name its tool list shows;
    authors write canonical names everywhere.
    """
    if not tools:
        return tools
    if is_tool is None:
        is_tool = _known_tool_name_predicate(tools)
    return [
        t.model_copy(
            update={
                "name": tool_canonical_to_wire(t.name) if "." in t.name else t.name,
                "description": tool_names_in_text_to_wire(t.description, is_tool),
                "json_schema": _schema_descriptions_to_wire(t.json_schema, is_tool),
            }
        )
        for t in tools
    ]


def _authored_prompt_to_wire(msg: "Message", is_tool: Callable[[str], bool]) -> "Message":
    """Copy of an authored system prompt with known tool names in wire form."""
    from motet.core.types import TextPart

    update: Dict[str, Any] = {"content": tool_names_in_text_to_wire(msg.content, is_tool)}
    if msg.content_parts:
        update["content_parts"] = [
            part.model_copy(update={"text": tool_names_in_text_to_wire(part.text, is_tool)})
            if isinstance(part, TextPart)
            else part
            for part in msg.content_parts
        ]
    return msg.model_copy(update=update)


def _known_tool_name_predicate(
    tools: List["CanonicalToolSchema"],
) -> Callable[[str], bool]:
    """Whether a dotted name in description text is a tool: in this request, MCP, a workflow, or registered.

    MCP names count without a registry entry: their proxies may exist only on
    the worker that runs ``tool_execution``. A bundle workflow's tool name
    (``workflow_<bundle>.<id>``) is not in the tool registry either.
    """
    from motet.core.tools.registry import registry

    in_request = {t.name for t in tools}

    def is_tool(name: str) -> bool:
        return (
            name in in_request
            or (name.startswith("mcp.") and name.count(".") == 2)
            or name.startswith("workflow_")
            or registry.supports(name)
        )

    return is_tool


def _schema_descriptions_to_wire(schema: Any, is_tool: Callable[[str], bool]) -> Any:
    """Copy of a JSON schema with tool names in every ``description`` string in wire form."""
    if isinstance(schema, dict):
        return {
            key: (
                tool_names_in_text_to_wire(value, is_tool)
                if key == "description" and isinstance(value, str)
                else _schema_descriptions_to_wire(value, is_tool)
            )
            for key, value in schema.items()
        }
    if isinstance(schema, list):
        return [_schema_descriptions_to_wire(value, is_tool) for value in schema]
    return schema


def _apply_wire_names_to_messages(
    messages: Optional[List["Message"]],
    is_tool: Optional[Callable[[str], bool]] = None,
) -> Optional[List["Message"]]:
    """Apply wire-format names on assistant tool calls and tool-result names (ADR-0137).

    Gemini matches ``function_response.name`` to the declared function name, so
    ``role="tool"`` ``Message.name`` must be wired the same way as the call.
    An authored system prompt (``AUTHORED_PROMPT_KEY`` in its metadata) gets
    its known tool names converted like a tool description; every other
    message's text is data and reaches the model as written.
    """
    from motet.core.models.adapters.tool_call_codec import tool_calls_from_message
    from motet.core.types import AUTHORED_PROMPT_KEY

    if not messages:
        return messages
    if is_tool is None:
        is_tool = _known_tool_name_predicate([])
    result: List["Message"] = []
    for msg in messages:
        if msg.role == "system" and (msg.metadata or {}).get(AUTHORED_PROMPT_KEY):
            result.append(_authored_prompt_to_wire(msg, is_tool))
            continue
        calls = tool_calls_from_message(msg)
        if msg.role == "assistant" and calls:
            wired = [
                tc.model_copy(update={"tool_name": tool_canonical_to_wire(tc.tool_name)})
                for tc in calls
            ]
            result.append(msg.model_copy(update={"tool_calls_canonical": wired}))
        elif msg.role == "tool" and msg.name and "." in msg.name:
            result.append(msg.model_copy(update={"name": tool_canonical_to_wire(msg.name)}))
        else:
            result.append(msg)
    return result


def _handle_stream_event(
    *,
    ev: Any,
    motet: Any,
    usage_data: Dict[str, Optional[int]],
    state: StreamEventResult,
    allow_citations: bool,
    error_label: str,
    stream_key: Optional[str] = None,
) -> StreamEventResult:
    """
    Process a single stream event and update state.
    
    Args:
        ev: The stream event to process
        motet: MotetContext for streaming tokens/events
        usage_data: Mutable dict to accumulate usage metrics
        state: Current stream state (will be updated and returned)
        allow_citations: Whether to process citation events
        error_label: Label for error messages (e.g., "Openai")
        stream_key: Optional Redis stream key; when set, tokens/events use this instead of motet.stream_key.
    
    Returns:
        Updated StreamEventResult with should_break=True if stream should end
    """
    from motet.core.types import (
        CitationsEvent,
        ErrorEvent,
        StopEvent,
        TextDeltaEvent,
        ThinkingEvent,
        ToolCallCompleteEvent,
        ToolCallDeltaEvent,
        ToolUseEvent,
        UsageEvent,
    )

    # Reset reasoning_delta for this event (only ThinkingEvent sets it)
    state.reasoning_delta = ""
    if (
        state.thinking_last_at is not None
        and state.thinking_ended_at is None
        and isinstance(ev, (TextDeltaEvent, ToolCallDeltaEvent))
    ):
        state.thinking_ended_at = time.monotonic()

    if isinstance(ev, TextDeltaEvent):
        token = ev.text
        state.tokens_streamed += 1
        state.final_content += token
        if state.new_paragraph:
            if not token.strip():
                return state
            token = "\n\n" + token.lstrip("\n")
            state.new_paragraph = False
        motet.stream_token(token, stream_key=stream_key)
        return state
    
    if allow_citations and isinstance(ev, CitationsEvent):
        state.citations = [c.model_dump() for c in ev.citations]
        motet.stream_event("citations", citations=state.citations, stream_key=stream_key)
        return state
    
    if isinstance(ev, ToolCallDeltaEvent):
        # Progress only: the completed call still arrives as ToolCallCompleteEvent and
        # remains the sole input to state.tool_calls_canonical. Streaming the fragments
        # matters because argument generation can run for minutes (a whole-file write),
        # and a consumer watching only text deltas sees silence for that whole window.
        motet.stream_event(
            "tool_call_delta",
            call_id=ev.call_id,
            tool_name=ev.tool_name,
            arguments_delta=ev.arguments_delta,
            stream_key=stream_key,
        )
        if ev.tool_name and ev.call_id not in state.activity_tool_calls:
            # The row a client shows says which tool the model is writing; later fragments add nothing.
            # Adapters put the canonical name on a delta (``inbound_tool_call_request``).
            from motet.core.commands.activity import write_activity

            state.activity_tool_calls.add(ev.call_id)
            write_activity(motet, label=MODEL_CALL_ACTIVITY, status="running", stream_key=stream_key,
                           detail=f"Preparing {ev.tool_name}")
        return state

    if isinstance(ev, ToolCallCompleteEvent):
        if state.tool_calls_canonical is None:
            state.tool_calls_canonical = []
        try:
            args_obj = json.loads(ev.arguments_json) if isinstance(ev.arguments_json, str) else None
        except (TypeError, ValueError) as e:
            # Malformed tool-call args; keep the raw string, args_obj=None
            logger.debug("tool_call_arguments_json_parse_failed", error=str(e))
            args_obj = None
        tc_dict: Dict[str, Any] = {
            "call_id": ev.call_id,
            "tool_name": ev.tool_name or "",
            "arguments_json": ev.arguments_json,
            "arguments": args_obj,
        }
        # ADR-0064: Include kind for provider-executed builtins
        if getattr(ev, "kind", None):
            tc_dict["kind"] = ev.kind
        # Provider thought signature (e.g. Gemini) — required for replay on later turns
        if getattr(ev, "thought_signature", None):
            tc_dict["thought_signature"] = ev.thought_signature
        state.tool_calls_canonical.append(tc_dict)
        return state
    
    if isinstance(ev, ToolUseEvent):
        if ev.kind == "provider":
            if state.provider_tool_uses is None:
                state.provider_tool_uses = []
            state.provider_tool_uses.append({"call_id": ev.tool_call_id, "tool_name": ev.tool_name,
                                             "arguments": dict(ev.metadata or {})})
        motet.stream_event(
            "tool_use",
            kind=ev.kind,
            tool_name=ev.tool_name,
            tool_call_id=ev.tool_call_id,
            status=ev.status,
            metadata=ev.metadata,
            stream_key=stream_key,
        )
        return state
    
    if isinstance(ev, ThinkingEvent):
        now = time.monotonic()
        ends_thinking = bool(ev.is_complete) and state.thinking_last_at is not None and state.thinking_ended_at is None
        if ends_thinking:
            state.thinking_ended_at = now
        elif state.thinking_ended_at is None:
            state.thinking_last_at = now
        # The frame that ends this call's thinking says how long it took.
        timing = {"thinking_ms": state.thinking_ms} if ends_thinking else {}
        motet.stream_event(
            "thinking",
            text=ev.text,
            is_complete=ev.is_complete,
            stream_key=stream_key,
            **timing,
        )
        # ADR-0064 R10: Return reasoning text for persistence (model_stream accumulates)
        state.reasoning_delta = ev.text if isinstance(ev.text, str) else ""
        # Capture opaque provider reasoning blocks (e.g. OpenAI encrypted reasoning items)
        # from the final event for stateless multi-turn replay. Not streamed to clients.
        blocks = getattr(ev, "blocks", None)
        if blocks:
            state.reasoning_blocks = blocks
        return state
    
    if isinstance(ev, UsageEvent):
        if ev.usage:
            usage_data["prompt_tokens"] = ev.usage.prompt_tokens
            usage_data["completion_tokens"] = ev.usage.output_tokens
            usage_data["total_tokens"] = ev.usage.total_tokens
            usage_data["cache_read_tokens"] = ev.usage.cache_read_tokens
            usage_data["cache_creation_tokens"] = ev.usage.cache_creation_tokens
            usage_data["cache_creation_1h_tokens"] = ev.usage.cache_creation_1h_tokens
            usage_data["reasoning_tokens"] = ev.usage.reasoning_tokens
        return state
    
    if isinstance(ev, ErrorEvent):
        from motet.core.models.adapters.provider_errors import ProviderError

        coded = ProviderError.from_error_event(ev, provider=error_label.lower())
        if coded is not None:
            raise coded
        raise RuntimeError(f"{error_label} stream error ({ev.error_type}): {ev.message}")
    
    if isinstance(ev, StopEvent):
        state.finish_reason = _stop_reason_to_finish_reason(ev.reason)
        if state.tool_calls_canonical:
            state.finish_reason = "tool_calls"
        state.should_break = True
        return state
    
    return state

# ================================================================================================
# DECORATED COMMAND PATTERN (ADR-0030) - RECOMMENDED FOR NEW CODE
# ================================================================================================


def _root_conversation_id_from_motet(motet: Any) -> Optional[str]:
    """Denormalized root for isolated child cost rollup, if present."""
    meta = getattr(motet, "metadata", None)
    if not isinstance(meta, dict):
        return None
    root = str(meta.get("root_conversation_id") or "").strip()
    return root or None


def _track_inference_cost(
    result: Dict[str, Any],
    motet,
    key: Optional["ResolvedProviderKey"] = None,
) -> Dict[str, Any]:
    """
    Track cost for model inference result (ADR-0018).
    
    Non-blocking, non-critical - failures are logged but don't impact inference.
    
    Args:
        result: Inference result dict with usage data
        motet: MotetContext for tenant/task info
        key: The provider key the call used: whose it was, and the tenant's
            own price for the model when its key sets one
        
    Returns:
        Result dict with cost_usd (None when unpriced) and key_source added
    """
    key_source = key.key_source.value if key is not None else "platform"
    result["key_source"] = key_source
    try:
        from motet.core.cost import track_model_result
        
        cost_usd = track_model_result(
            result,
            tenant_id=motet.tenant_id,
            task_id=motet.task_id,
            conversation_id=motet.conversation_id,
            command_id=motet.command_id,
            principal_id=getattr(motet, "principal_id", None) or None,
            root_conversation_id=_root_conversation_id_from_motet(motet),
            key_source=key_source,
            tenant_price=key.price_for(result.get("model_name")) if key is not None else None,
        )
        result["cost_usd"] = cost_usd
        # The call's price joins this command's running spend, which its envelope carries to its caller.
        add_spend = getattr(motet, "add_spend", None)
        if callable(add_spend):
            add_spend(cost_usd)
    except Exception as e:
        # The inference succeeded; its cost was not recorded. The result still answers, the gap is logged loudly.
        logger.warning("model_inference_cost_tracking_failed", task_id=motet.task_id, command_id=motet.command_id,
                       tenant_id=motet.tenant_id, model_name=result.get("model_name"), error=str(e),
                       error_type=type(e).__name__, exc_info=True)
    
    return result


def _check_budget_before_inference(motet, provider: str, model_name: str) -> None:
    """
    Check budget before model inference: the organization's limits and the
    calling principal's own.

    Raises BudgetExceededError if budget limit is exceeded.
    Non-blocking for budget warnings (logs but continues).
    
    Args:
        motet: MotetContext for tenant info
        provider: Model provider
        model_name: Model name for cost estimation
    """
    try:
        from motet.core.cost import check_budget_before_inference
        
        tenant_id = motet.tenant_id
        if not tenant_id:
            return
        
        # Check budget - raises BudgetExceededError if blocked
        check_budget_before_inference(
            tenant_id=tenant_id,
            provider=provider,
            model=model_name,
            estimated_tokens=1000,  # Conservative estimate
            principal_id=getattr(motet, "principal_id", None),
        )
    except ImportError:
        # Cost module not available
        pass
    except Exception as e:
        # Log budget check failures but don't block inference
        # The BudgetExceededError is re-raised by check_budget_before_inference
        if "BudgetExceededError" in type(e).__name__:
            raise
        logger.debug("budget_check_failed", error=str(e))


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Generate text embeddings for one or more strings via the distributed embedding service.",
    timeout_seconds=30,
)
def embedding_generation(data: EmbeddingData) -> Dict[str, Any]:
    """
    Generate embeddings for texts using distributed embedding service.
    
    This is the RECOMMENDED way to generate embeddings using the decorator pattern (ADR-0030).
    
    Args:
        data: EmbeddingData with texts and optional model
        
    Returns:
        Dict with embeddings, model, and count
        
    Example:
        result = motet.do(
            embedding_generation,
            data=EmbeddingData(texts=["hello", "world"], model="all-minilm-l6-v2")
        )
    """
    motet = get_motet_context()
    
    # Access embedding service from worker context
    embedding_service = motet._worker_context.get("embedding_service")
    if not embedding_service:
        raise ValueError("Embedding service not available in worker context")
    
    embeddings = embedding_service.embed_batch(data.texts, model=data.model)
    
    return {
        "embeddings": embeddings,
        "model": data.model,
        "count": len(embeddings)
    }


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="List the configured models as descriptors (provider, name, capabilities, limits).",
    timeout_seconds=30,
)
def model_list(data: ModelListData) -> Dict[str, Any]:
    """The models the worker that runs this has configured, as descriptors.

    A bundle worker holds its own bundle's models only; it asks a standard
    worker, which holds every bundle's, through this command.
    """
    from motet.core.commands.context.descriptors import descriptors, model_descriptor
    from motet.core.models.registry import model_registry

    rows = descriptors(model_registry.list(provider=data.provider), model_descriptor)
    return {"models": rows, "count": len(rows)}


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Run non-streaming LLM inference via the model registry (chat completion, structured output, embeddings-adjacent text generation).",
    timeout_seconds=300,
    activity=MODEL_CALL_ACTIVITY,
)
def model_inference(data: ModelInferenceData) -> Dict[str, Any]:
    """
    Execute model inference using distributed agents or model registry.
    
    This is the RECOMMENDED way to execute model inference using the decorator pattern (ADR-0030).
    
    Supports:
    - API-based inference (OpenAI, Anthropic, etc.) via model registry
    - Native function calling (ADR-0045) via tools parameter
    - Automatic credential management via vault
    
    Args:
        data: ModelInferenceData with messages, model settings, and optional tools
        
    Returns:
        Dict with inference results, token counts, and timing
        
    Example:
        result = motet.do(
            model_inference,
            data=ModelInferenceData(
                messages=[Message(role="user", content="Hello")],
                model_settings={
                    "provider": "openai",
                    "model_name": "gpt-4",
                    "temperature": 0.7,
                    "max_tokens": 1000
                }
            )
        )
    """
    motet = get_motet_context()
    time.time()
    
    model_settings = data.model_settings or {}
    request_context = data.request_context
    provider = model_settings.get("provider")
    model_name = model_settings.get("model_name")

    # ADR-0064: Canonical-only execution. Always resolve provider/model_name via Config.
    from motet.core.config import get_config
    cfg = get_config()
    
    provider, model_name = _resolve_provider_and_model(cfg, provider, model_name)
    note_model(provider, model_name)  # this call's audit row names the model it resolved
    _note_model_call(motet, model_name, getattr(data, "stream_key", None))

    if not provider or not model_name:
        raise ValueError("model_inference requires model_settings.provider and model_settings.model_name")
    
    # ADR-0018: Check budget before inference (raises BudgetExceededError if blocked)
    _check_budget_before_inference(motet, provider, model_name)

    # Ensure identity context exists so tenant-scoped ModelProfiles can be applied even
    # when call-sites omit request_context (ADR-0064).
    request_context = _ensure_request_context_identity(motet=motet, request_context=request_context)
    request_context = _apply_model_profile_name(motet=motet, request_context=request_context, cfg=cfg)

    # ADR-0062: auto-enable multimodal rendering by augmenting request_context (not model_settings)
    request_context = _build_request_context_for_multimodal(
        motet=motet,
        messages=data.messages,
        provider=provider,
        model_name=model_name,
        request_context=request_context,
    )

    logger.info("model_inference_model_selected", provider=provider, model=model_name)

    # ADR-0064: Adapter routing (request -> model profile -> ModelSpec -> env)
    selection, effective_model_settings, route_override, spec = _select_adapter_and_effective_model_settings(
        provider=str(provider or ""),
        model_name=str(model_name or ""),
        model_settings=dict(model_settings or {}),
        request_context=request_context,
        cfg=cfg,
    )

    # ADR-0064: Unified adapter routing for all providers
    if selection.adapter_name:
        from motet.core.models.adapters import adapter_registry
        from motet.core.types import LLMRequest, ToolCallRequest

        adapter_name = selection.adapter_name
        adapter_provider = selection.provider or provider
        note_model(adapter_provider, model_name)

        provider_key = _resolve_provider_key(motet=motet, provider=adapter_provider)
        normalized_credentials = _normalize_adapter_credentials(
            adapter_provider, provider_key, spec=spec
        )

        adapter = adapter_registry.build(
            adapter_provider,
            adapter_name,
            credentials=normalized_credentials,
        )

        canonical_tools = _tools_to_canonical(data.tools, strict=getattr(cfg, "strict_canonical_tools", True))
        # Agent tools forwarded to the model (pre-builtin-merge) for honest
        # observability — distinct from the provider built-in flags below.
        request_tool_names = _tool_names_from(canonical_tools)
        request_tool_count = len(request_tool_names)
        canonical_tools, tools_enabled, tools, tools_configured = _apply_builtin_tools(
            provider=adapter_provider,
            model_name=model_name,
            canonical_tools=canonical_tools,
            cfg=cfg,
            route_override=route_override,
            adapter=adapter,
            adapter_name=adapter_name,
            spec=spec,
            request_enable_tools=effective_model_settings.get("enable_tools"),
            request_tools_explicitly_empty=(data.tools is not None and len(data.tools) == 0),
            **_oversight_scope(motet, request_context),
        )
        canonical_tools, wire_messages = _apply_wire_names_to_request(
            canonical_tools, data.messages
        )
        # Use spec.name as provider model ID so alias registry keys (e.g. claude-opus-4.8)
        # still send the correct model ID to the API.
        provider_model_id = spec.name if spec else model_name
        llm_req = LLMRequest(
            messages=wire_messages or [],
            tools=canonical_tools,
            # ADR-0114: forward the canonical structured-output contract so
            # adapters that support it (e.g. local GBNF-constrained decoding)
            # can guarantee parseable output.
            output_contract=getattr(data, "output_contract", None),
            model_settings={**(effective_model_settings or {}), "model_name": provider_model_id, "provider": adapter_provider},
            request_context=request_context,
            skill_refs=getattr(data, "skill_refs", None),
        )

        inference_start = time.time()
        try:
            llm_resp = adapter.complete(llm_req)
        except Exception as exc:
            _raise_if_provider_error(exc, provider=adapter_provider, model_name=model_name,
                                     provider_key=provider_key, operation="model_inference")
            raise
        inference_time = time.time() - inference_start

        tool_calls_canonical: List[Dict[str, Any]] = []
        for item in llm_resp.output_items:
            if isinstance(item, ToolCallRequest):
                tc = item.model_dump(mode="json", exclude_none=True)
                tool_calls_canonical.append(tc)

        citations_out = _citations_payload(llm_resp)
        raw_meta = llm_resp.raw_provider_metadata or {}
        _observe_provider_tools(motet, str(adapter_provider), tools_enabled,
                                tool_calls_canonical + list(raw_meta.get("server_tool_calls") or []), None, citations_out)

        finish_reason = _stop_reason_to_finish_reason(llm_resp.stop_reason)
        if tool_calls_canonical:
            finish_reason = "tool_calls"

        return _track_inference_cost({
            "inference_time_seconds": inference_time,
            "inference_backend": "adapter",
            "adapter": f"{adapter_provider}:{adapter_name}",
            "adapter_selection_source": selection.source,
            "provider": adapter_provider,
            "model_name": model_name,
            "tools_enabled": tools_enabled,
            "tools": tools,
            "tools_configured": tools_configured,
            "request_tool_count": request_tool_count,
            "request_tool_names": request_tool_names,
            "content": llm_resp.output_text or "",
            "citations": citations_out,
            "model": f"{adapter_provider}:{model_name}",
            "finish_reason": finish_reason,
            # ADR-0064: canonical tool call envelope (required)
            "tool_calls_canonical": tool_calls_canonical or None,
            # ADR-0064 R10: Reasoning for multi-turn replay (agentic loop persists on assistant message)
            "reasoning_content": getattr(llm_resp, "reasoning_content", None),
            "reasoning_blocks": getattr(llm_resp, "reasoning_blocks", None),
            # ADR-0064: effective thinking settings used for this request (for debugging/observability)
            "enable_thinking": effective_model_settings.get("enable_thinking"),
            "reasoning_effort": effective_model_settings.get("reasoning_effort"),
            "prompt_tokens": (llm_resp.usage.prompt_tokens if llm_resp.usage else None),
            "completion_tokens": (llm_resp.usage.output_tokens if llm_resp.usage else None),
            "total_tokens": (llm_resp.usage.total_tokens if llm_resp.usage else None),
            # ADR-0064 R9: Extended usage envelope
            "cache_read_tokens": (llm_resp.usage.cache_read_tokens if llm_resp.usage else None),
            "cache_creation_tokens": (llm_resp.usage.cache_creation_tokens if llm_resp.usage else None),
            "cache_creation_1h_tokens": (llm_resp.usage.cache_creation_1h_tokens if llm_resp.usage else None),
            "reasoning_tokens": (llm_resp.usage.reasoning_tokens if llm_resp.usage else None),
            "raw": (llm_resp.raw_provider_metadata.get("raw") if llm_resp.raw_provider_metadata else None),
        }, motet, provider_key)

    raise ValueError(
        "No adapter available for provider/model."
    )


def _fetch_image_bytes(image: Any) -> tuple[bytes, str]:
    """
    Resolve a GeneratedImage (ADR-0113) into raw bytes + mime type.

    Prefers inline base64; falls back to fetching a temporary provider URL (which can expire).
    """
    mime_type = getattr(image, "mime_type", None) or "image/png"
    b64 = getattr(image, "base64_data", None)
    if b64:
        try:
            return base64.b64decode(b64), mime_type
        except Exception as e:
            raise ValueError(f"Invalid base64 image data: {e}") from e

    url = getattr(image, "url", None)
    if url:
        response = portal_request("GET", str(url), timeout=30.0, follow_redirects=True)
        ctype = response.headers.get("content-type") or mime_type
        return response.content, ctype

    raise ValueError("GeneratedImage has neither base64_data nor url")


@motet.command(
    open_to=OpenTo.MEMBERS,
    description=(
        "Generate image(s) from a text prompt, or redraw source images following the prompt, and store "
        "them as artifacts for later use in the conversation."
    ),
    timeout_seconds=300,
)
def image_generation(data: ImageGenerationData) -> Dict[str, Any]:
    """
    Generate image(s) from a text prompt, or edit source images, and store them as artifacts (ADR-0113).

    With ``input_image_artifact_ids`` the adapter edits those images (OpenAI ``images.edit``),
    reading them as the requesting person; without, it generates from the prompt alone.

    This is the dedicated text-to-image path (Pattern B). It routes provider/model via the
    same ADR-0064 precedence as model_inference, capability-gates on image generation, calls
    the adapter's generate_images(), stores each image via create_artifact
    (ArtifactKind.GENERATED_IMAGE), and returns canonical artifact-backed MediaParts.

    Args:
        data: ImageGenerationData with prompt and model settings.

    Returns:
        Dict with artifact_ids, media (serialized MediaParts), provider/model, and counts.

    Example:
        result = motet.do(
            image_generation,
            data=ImageGenerationData(
                prompt="a watercolor fox in a misty forest",
                model_settings={"provider": "openai", "model_name": "gpt-image-2.6-sunburst"},
                size="1024x1024",
            ),
        )
    """
    motet = get_motet_context()
    time.time()

    model_settings = data.model_settings or {}
    request_context = data.request_context
    provider = model_settings.get("provider")
    model_name = model_settings.get("model_name")

    from motet.core.config import get_config
    cfg = get_config()

    # ADR-0113: default to the configured image model (not the text chat model).
    provider, model_name = _resolve_image_provider_and_model(cfg, provider, model_name)
    note_model(provider, model_name)  # this call's audit row names the model it resolved
    if not provider or not model_name:
        raise ValueError("image_generation requires model_settings.provider and model_settings.model_name")

    if not (data.prompt or "").strip():
        raise ValueError("image_generation requires a non-empty prompt")

    # ADR-0018: budget gate before an (often expensive) image call.
    _check_budget_before_inference(motet, provider, model_name)

    request_context = _ensure_request_context_identity(motet=motet, request_context=request_context)
    request_context = _apply_model_profile_name(motet=motet, request_context=request_context, cfg=cfg)

    selection, effective_model_settings, route_override, spec = _select_adapter_and_effective_model_settings(
        provider=str(provider or ""),
        model_name=str(model_name or ""),
        model_settings=dict(model_settings or {}),
        request_context=request_context,
        cfg=cfg,
    )

    if not selection.adapter_name:
        raise ValueError("No adapter available for provider/model for image generation")

    from motet.core.models.adapters import adapter_registry
    from motet.core.types import ImageGenerationRequest, MediaPart
    from motet.core.artifacts.types import ArtifactKind
    from motet.core.commands.builtin.artifacts import create_artifact
    from motet.core.commands.command_data_classes import CreateArtifactData

    adapter_provider = selection.provider or provider
    note_model(adapter_provider, model_name)
    provider_key = _resolve_provider_key(motet=motet, provider=adapter_provider)
    normalized_credentials = _normalize_adapter_credentials(adapter_provider, provider_key, spec=spec)
    adapter = adapter_registry.build(adapter_provider, selection.adapter_name, credentials=normalized_credentials)

    # ADR-0113: capability gate. Fail fast rather than routing to a text-only model.
    caps = adapter.capabilities(model=model_name)
    if not bool(getattr(caps, "supports_image_generation", False)):
        raise ValueError(
            f"Model {adapter_provider}:{model_name} does not support image generation "
            f"(CAP_IMAGE_GENERATION). Choose an image-generation-capable model."
        )

    provider_model_id = spec.name if spec else model_name

    # Resolve optional input images (edit/variation) to canonical MediaParts.
    input_images: Optional[List[MediaPart]] = None
    if data.input_image_artifact_ids:
        input_images = [
            MediaPart(type="media", media_type="image", mime_type="image/png", artifact_id=aid)
            for aid in data.input_image_artifact_ids
        ]

    img_req = ImageGenerationRequest(
        prompt=data.prompt,
        n=int(data.n or 1),
        size=data.size,
        quality=data.quality or get_config().image_default_quality or None,
        complexity=data.complexity,
        background=data.background,
        input_images=input_images,
        model_settings={**(effective_model_settings or {}), "model_name": provider_model_id, "provider": adapter_provider},
        request_context=request_context,
    )

    logger.info(
        "image_generation_started",
        **motet.log_fields(provider=adapter_provider, model=model_name, n=int(data.n or 1),
                           source_images=len(input_images or []))
    )

    gen_start = time.time()
    try:
        img_resp = adapter.generate_images(img_req)
    except Exception as exc:
        _raise_if_provider_error(exc, provider=adapter_provider, model_name=model_name,
                                 provider_key=provider_key, operation="image_generation")
        raise
    inference_time = time.time() - gen_start

    artifact_ids: List[str] = []
    media: List[Dict[str, Any]] = []
    for idx, image in enumerate(img_resp.images or []):
        payload, content_type = _fetch_image_bytes(image)
        filename = data.filename or f"generated_{idx}.png"
        created = motet.do(
            create_artifact,
            data=CreateArtifactData(
                payload=payload,
                content_type=content_type,
                kind=ArtifactKind.GENERATED_IMAGE.value,
                filename=filename,
                trigger_derivations=bool(data.trigger_derivations),
                ttl_seconds=data.ttl_seconds,
                metadata={
                    "source": "image_generation",
                    "provider": adapter_provider,
                    "model_name": model_name,
                    "prompt": data.prompt,
                    "revised_prompt": getattr(image, "revised_prompt", None),
                    "source_artifact_ids": list(data.input_image_artifact_ids or []) or None,
                },
            ),
        )
        artifact_id = created.get("artifact_id") if isinstance(created, dict) else None
        if artifact_id:
            artifact_ids.append(artifact_id)
            media.append(
                MediaPart(
                    type="media",
                    media_type="image",
                    mime_type=content_type,
                    artifact_id=artifact_id,
                ).model_dump(exclude_none=True)
            )

    logger.info(
        "image_generation_completed",
        **motet.log_fields(
            provider=adapter_provider,
            model=model_name,
            images=len(artifact_ids),
            inference_time_seconds=inference_time,
        )
    )

    result = {
        "provider": adapter_provider,
        "model_name": model_name,
        "model": f"{adapter_provider}:{model_name}",
        "adapter": f"{adapter_provider}:{selection.adapter_name}",
        "adapter_selection_source": selection.source,
        "inference_backend": "adapter",
        "inference_time_seconds": inference_time,
        "image_count": len(artifact_ids),
        "edited_from": list(data.input_image_artifact_ids or []),
        "artifact_ids": artifact_ids,
        "media": media,
        "prompt_tokens": (img_resp.usage.prompt_tokens if img_resp.usage else None),
        "completion_tokens": (img_resp.usage.output_tokens if img_resp.usage else None),
        "total_tokens": (img_resp.usage.total_tokens if img_resp.usage else None),
    }
    return _track_inference_cost(result, motet, provider_key)


_STREAM_CANCEL_PROBE_SECONDS = 0.5
_CHARS_PER_TOKEN_ESTIMATE = 4
# A media part (an image, audio, video or file) sent to the model, when the
# stream was cut before the provider priced it: providers bill an image from
# about 85 tokens (a small one at low detail) to about 1,600 (a full-size one),
# so a flat figure near the top keeps a cancelled multimodal turn from
# reading as text-only.
_MEDIA_PART_TOKENS_ESTIMATE = 1000


def _estimate_cancelled_usage(messages: Any, streamed_text: str, tools: Any = None) -> Dict[str, int]:
    """
    Estimate usage for a stream cut off before the provider reported usage.

    Providers send usage at the end of a stream, so a cancelled stream has
    none, yet the provider bills the prompt and every token generated before
    the connection closed. Roughly four characters per token for the prompt
    (message text, or the text parts of a multimodal message, plus the tool
    schemas sent with it) and for the text streamed so far, and
    ``_MEDIA_PART_TOKENS_ESTIMATE`` for each media part.
    """
    prompt_chars = 0
    media_parts = 0
    for message in messages or []:
        parts = getattr(message, "content_parts", None)
        if parts is None and isinstance(message, dict):
            parts = message.get("content_parts")
        if parts:
            for part in parts:
                kind = getattr(part, "type", None) or (part.get("type") if isinstance(part, dict) else None)
                if kind == "media":
                    media_parts += 1
                else:
                    text = getattr(part, "text", None) or (part.get("text") if isinstance(part, dict) else None)
                    prompt_chars += len(str(text or ""))
            continue
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        prompt_chars += len(content) if isinstance(content, str) else len(str(content or ""))
    for tool in tools or []:
        dump = getattr(tool, "model_dump_json", None)
        prompt_chars += len(dump()) if callable(dump) else len(str(tool))
    prompt_tokens = max(1, prompt_chars // _CHARS_PER_TOKEN_ESTIMATE + media_parts * _MEDIA_PART_TOKENS_ESTIMATE)
    output_tokens = len(streamed_text or "") // _CHARS_PER_TOKEN_ESTIMATE
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": output_tokens,
        "total_tokens": prompt_tokens + output_tokens,
    }


def _stream_cancel_probe(motet: Any, interval: float = _STREAM_CANCEL_PROBE_SECONDS) -> Callable[[], bool]:
    """
    Return a cheap check for whether this command's task has been cancelled.

    The check reads the command's inherited cancel scopes plus its task id at
    most once per ``interval`` seconds, so a fast token stream costs one Redis
    ``EXISTS`` per half second. Only a confirmed cancel stops the stream; an
    unknown Redis state lets the stream continue.
    """
    from motet.core.distributed.task_control import append_cancel_scope, probe_scopes_cancelled

    raw = getattr(motet, "cancel_scopes", None)
    scopes = append_cancel_scope(
        list(raw) if isinstance(raw, (list, tuple)) else None,
        str(getattr(motet, "task_id", None) or "").strip() or None,
    )
    tenant_id = getattr(motet, "tenant_id", None)
    last_check = time.monotonic()

    def cancelled() -> bool:
        nonlocal last_check
        if not scopes:
            return False
        now = time.monotonic()
        if now - last_check < interval:
            return False
        last_check = now
        return probe_scopes_cancelled(scopes, tenant_id=tenant_id) == "cancelled"

    return cancelled


@motet.command(
    open_to=OpenTo.MEMBERS,
    description="Run streaming LLM inference with real-time token events on the task stream for interactive replies.",
    timeout_seconds=300,
    activity=MODEL_CALL_ACTIVITY,
)
def model_stream(data: ModelStreamData) -> Dict[str, Any]:
    """
    Execute model inference with real-time token streaming to Redis.
    
    This is the RECOMMENDED way to stream model responses using the decorator pattern (ADR-0030).
    
    Streams tokens to Redis as they arrive, enabling real-time UI updates.
    
    Args:
        data: ModelStreamData with messages, stream_key, and model settings
        
    Returns:
        Dict with tokens_streamed and final_content
        
    Example:
        result = motet.do(
            model_stream,
            data=ModelStreamData(
                messages=[Message(role="user", content="Tell me a story")],
                stream_key="stream:task-123:response",
                model_settings={
                    "provider": "openai",
                    "model_name": "gpt-4",
                    "temperature": 0.7,
                    "max_tokens": 2000
                }
            )
        )
    """
    motet = get_motet_context()
    body_started = time.monotonic()

    model_settings = data.model_settings or {}
    request_context = data.request_context
    provider = model_settings.get("provider")
    model_name = model_settings.get("model_name")

    # ADR-0064: Canonical-only execution. Always resolve provider/model_name via Config.
    from motet.core.config import get_config
    cfg = get_config()

    provider, model_name = _resolve_provider_and_model(cfg, provider, model_name)
    note_model(provider, model_name)  # this call's audit row names the model it resolved
    _note_model_call(motet, model_name, data.stream_key)

    # ADR-0018: Check budget before inference (raises BudgetExceededError if blocked)
    if provider and model_name:
        _check_budget_before_inference(motet, provider, model_name)

    provider_key: Optional["ResolvedProviderKey"] = None

    # Get Redis connection for streaming
    from motet.core.distributed.redis_manager import get_sync_redis_client
    redis_client = get_sync_redis_client()
    
    # Use motet.stream_key for writing (set from data.stream_key in decorator when present)
    stream_key = motet.stream_key
    # Capture requested stream_key from input so response echoes it (avoids mismatch if motet used fallback)
    _requested_stream_key = getattr(data, "stream_key", None) if hasattr(data, "stream_key") else None
    if not (_requested_stream_key and str(_requested_stream_key).strip()) and isinstance(data, dict):
        _requested_stream_key = data.get("stream_key")
    response_stream_key = (_requested_stream_key and str(_requested_stream_key).strip()) or stream_key

    # Stream state (uses dataclass for cleaner event handling)
    stream_state = StreamEventResult(new_paragraph=bool(getattr(data, "new_paragraph", False)))
    inference_backend = "model_registry"
    adapter_used: Optional[str] = None
    adapter_selection_source: Optional[str] = None
    tools_enabled: bool = False
    tools: List[str] = []
    tools_configured: bool = False
    # Agent (request) tools actually forwarded to the model, distinct from the
    # provider-native built-in tools tracked by tools_enabled/tools above. The
    # built-in flags read false even when the agent passes a full tool list
    # (e.g. local models inject schemas into the prompt), which is misleading
    # when debugging "did the model get tools?"; these fields make it explicit.
    request_tool_count: int = 0
    request_tool_names: List[str] = []
    # ADR-0064 R9: Usage accumulation from streaming events
    usage_data: Dict[str, Optional[int]] = {
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
        "cache_creation_1h_tokens": None,
        "reasoning_tokens": None,
    }
    # ADR-0064 R10: Accumulate reasoning from ThinkingEvent (used in adapter stream path)
    reasoning_content_parts: List[str] = []
    # True when a cancelled stream's usage had to be estimated (no usage event).
    usage_estimated = False
    
    try:
        # NOTE: Do NOT clear the stream key - unified task-level streaming (ADR-0050)
        # All commands write to the same task:{task_id}:response stream
        # Clearing here would delete all previous events from other commands
        logger.debug("model_stream_start", stream_key=stream_key)
        
        # Use model registry for all streaming calls (ADR-0064)
        if provider and model_name:
            # Ensure identity context exists so tenant-scoped ModelProfiles can be applied even
            # when call-sites omit request_context (ADR-0064).
            request_context = _ensure_request_context_identity(motet=motet, request_context=request_context)
            request_context = _apply_model_profile_name(motet=motet, request_context=request_context, cfg=cfg)

            # ADR-0062: auto-enable multimodal rendering by augmenting request_context (not model_settings)
            request_context = _build_request_context_for_multimodal(
                motet=motet,
                messages=data.messages,
                provider=provider,
                model_name=model_name,
                request_context=request_context,
            )

            used_adapter = False
            selection, effective_model_settings, route_override, spec = _select_adapter_and_effective_model_settings(
                provider=str(provider or ""),
                model_name=str(model_name or ""),
                model_settings=dict(model_settings or {}),
                request_context=request_context,
                cfg=cfg,
            )
            adapter_selection_source = selection.source

            # ADR-0064: Unified adapter routing for all providers
            if selection.adapter_name:
                from motet.core.models.adapters import adapter_registry
                from motet.core.types import LLMRequest

                used_adapter = True
                inference_backend = "adapter"
                adapter_provider = selection.provider or provider
                note_model(adapter_provider, model_name)
                adapter_used = f"{adapter_provider}:{selection.adapter_name}"
                
                provider_key = _resolve_provider_key(motet=motet, provider=adapter_provider)
                normalized_credentials = _normalize_adapter_credentials(
                    adapter_provider, provider_key, spec=spec
                )
                
                adapter = adapter_registry.build(
                    adapter_provider,
                    selection.adapter_name,
                    credentials=normalized_credentials,
                )

                canonical_tools = _tools_to_canonical(data.tools, strict=getattr(cfg, "strict_canonical_tools", True))
                # Record the agent tools forwarded to the model (pre-builtin-merge)
                # for honest observability — these are what actually reach the model.
                request_tool_names = _tool_names_from(canonical_tools)
                request_tool_count = len(request_tool_names)
                canonical_tools, tools_enabled, tools, tools_configured = _apply_builtin_tools(
                    provider=adapter_provider,
                    model_name=model_name,
                    canonical_tools=canonical_tools,
                    cfg=cfg,
                    route_override=route_override,
                    adapter=adapter,
                    adapter_name=selection.adapter_name,
                    spec=spec,
                    request_enable_tools=effective_model_settings.get("enable_tools"),
                    request_tools_explicitly_empty=(data.tools is not None and len(data.tools) == 0),
                    **_oversight_scope(motet, request_context),
                )
                canonical_tools, wire_messages = _apply_wire_names_to_request(
                    canonical_tools, data.messages
                )
                # Use spec.name as provider model ID so alias registry keys (e.g. claude-opus-4.8)
                # still send the correct model ID to the API.
                provider_model_id = spec.name if spec else model_name
                llm_req = LLMRequest(
                    messages=wire_messages or [],
                    tools=canonical_tools,
                    # ADR-0114: forward the canonical structured-output contract
                    # so adapters that support it (e.g. local GBNF-constrained
                    # decoding) can guarantee parseable output.
                    output_contract=getattr(data, "output_contract", None),
                    model_settings={**(effective_model_settings or {}), "model_name": provider_model_id, "provider": adapter_provider},
                    request_context=request_context,
                    skill_refs=getattr(data, "skill_refs", None),
                )

                allow_citations = True

                stream_cancelled = _stream_cancel_probe(motet)
                stream_state.call_started_at = time.monotonic()
                adapter_events = adapter.stream(llm_req)
                try:
                    for ev in adapter_events:
                        if stream_cancelled():
                            # The task was cancelled (stop button, client
                            # disconnect): close the provider stream so the
                            # model stops generating and billing.
                            stream_state.finish_reason = "cancelled"
                            logger.info(
                                "model_stream_cancelled",
                                task_id=getattr(motet, "task_id", None),
                                tokens_streamed=stream_state.tokens_streamed,
                            )
                            break
                        stream_state = _handle_stream_event(
                            ev=ev,
                            motet=motet,
                            usage_data=usage_data,
                            state=stream_state,
                            allow_citations=allow_citations,
                            error_label=str(adapter_provider).title(),
                            stream_key=response_stream_key,
                        )
                        if stream_state.reasoning_delta:
                            reasoning_content_parts.append(stream_state.reasoning_delta)
                        if stream_state.should_break:
                            break
                except Exception as exc:
                    _raise_if_provider_error(exc, provider=adapter_provider, model_name=model_name,
                                             provider_key=provider_key, operation="model_stream")
                    raise
                finally:
                    close = getattr(adapter_events, "close", None)
                    if callable(close):
                        close()

                if stream_state.finish_reason == "cancelled" and usage_data.get("prompt_tokens") is None:
                    usage_data.update(
                        _estimate_cancelled_usage(
                            wire_messages, stream_state.final_content or "", tools=canonical_tools
                        )
                    )
                    usage_estimated = True

            if not used_adapter:
                raise ValueError(
                    "No adapter available for provider/model."
                )
        else:
            raise ValueError("model_stream requires model_settings.provider and model_settings.model_name")
        
        # Send stream completion event (not task-level "end" - that's sent by agent_turn)
        # Ensure any buffered tokens flush before completion (use same stream as tokens).
        motet.flush_token_buffer(stream_key=response_stream_key)
        motet.stream_event("stream_complete", final=stream_state.final_content, stream_key=response_stream_key)
        
        # NOTE: Do NOT set expiration - only the root turn command manages stream TTL (ADR-0050)
        
    except Exception as e:
        # The model call failed: say so on the stream without ending it. A reader
        # treats ``error`` as the end of a turn; this one is followed by the loop's
        # own error and the turn's ``end`` (or a task's ``task_end``).
        try:
            motet.stream_event("model_error", error=str(e))
        except Exception:
            # Best-effort error event; don't mask original exception
            logger.warning("model_stream_error_event_emit_failed", exc_info=True)
        raise
    finally:
        redis_client.close()
    
    # ADR-0064 R10: Full reasoning_content for persistence (from stream ThinkingEvent accumulation)
    reasoning_content_str = "".join(reasoning_content_parts) if reasoning_content_parts else None
    if reasoning_content_str:
        logger.debug("model_stream_thinking_time", thinking_ms=stream_state.thinking_ms)
    _observe_provider_tools(motet, str(provider or ""), tools_enabled, stream_state.tool_calls_canonical,
                            stream_state.provider_tool_uses, stream_state.citations)

    # effective_model_settings is set inside the provider/model_name block; use it for observability
    effective_settings = effective_model_settings if (provider and model_name) else {}
    result = {
        "tokens_streamed": stream_state.tokens_streamed,
        "stream_key": response_stream_key,
        "final_content": stream_state.final_content,
        # ADR-0064: canonical tool call envelope (preferred for internal execution)
        "tool_calls_canonical": stream_state.tool_calls_canonical,
        "citations": stream_state.citations,
        "finish_reason": stream_state.finish_reason,
        # ADR-0064 R10: Reasoning for multi-turn replay (agentic loop persists on assistant message)
        "reasoning_content": reasoning_content_str,
        "reasoning_blocks": stream_state.reasoning_blocks,  # Opaque provider blocks from final ThinkingEvent (e.g. OpenAI encrypted reasoning)
        # Display only: how long this call thought (request to end of thinking).
        "thinking_ms": stream_state.thinking_ms if reasoning_content_str else None,
        # Display only: this call's activity row as the client saw it, for the turn to store.
        "model_call": _model_call_row(motet, model_name, body_started),
        "usage_estimated": usage_estimated,
        # ADR-0064: execution provenance (additive)
        "inference_backend": inference_backend,
        "adapter": adapter_used,
        "adapter_selection_source": adapter_selection_source,
        "provider": provider,
        "model_name": model_name,
        # ADR-0064: effective thinking settings used for this request (for debugging/observability)
        "enable_thinking": effective_settings.get("enable_thinking"),
        "reasoning_effort": effective_settings.get("reasoning_effort"),
        # ADR-0064: provider-native built-in tools (additive)
        "tools_enabled": tools_enabled,
        "tools": tools,
        "tools_configured": tools_configured,
        # Agent/request tools actually forwarded to the model (distinct from the
        # provider built-in flags above, which are false for prompt-injected tools).
        "request_tool_count": request_tool_count,
        "request_tool_names": request_tool_names,
        # ADR-0064 R9: Extended usage envelope from streaming
        "prompt_tokens": usage_data["prompt_tokens"],
        "completion_tokens": usage_data["completion_tokens"],
        "total_tokens": usage_data["total_tokens"],
        "cache_read_tokens": usage_data["cache_read_tokens"],
        "cache_creation_tokens": usage_data["cache_creation_tokens"],
        "cache_creation_1h_tokens": usage_data["cache_creation_1h_tokens"],
        "reasoning_tokens": usage_data["reasoning_tokens"],
    }
    
    # ADR-0018: Track cost to Redis (non-blocking, non-critical)
    return _track_inference_cost(result, motet, provider_key)


@motet.command(
    open_to=OpenTo.INTERNAL,
    description=(
        "Check the organization's staged provider key (one with its own endpoint) with one call to its endpoint, "
        "from the organization's own seat. Returns ok and a message; never the key."
    ),
    timeout_seconds=30,
)
def provider_key_check(data: ProviderKeyCheckData) -> Dict[str, Any]:
    """The validation call for a key the providers API staged as ``provider:{provider}:pending``."""
    from motet.core.commands.context.core import runtime_vault_client
    from motet.core.models.provider_key_check import KeyCheck, check_provider_key
    from motet.core.models.provider_key_store import known_provider, staged_credential_id
    from motet.core.models.provider_keys import ProviderKeyDocument

    motet = get_motet_context()
    provider = known_provider(data.provider)
    client = runtime_vault_client(motet)
    if client is None:
        from motet.core.security.vault_client import get_vault_client

        client = get_vault_client()
    raw, failure = client.read_as_runtime(staged_credential_id(provider), tenant_id=motet.tenant_id)
    if failure or not raw:
        return KeyCheck(False, f"The staged key could not be read ({failure or 'not found'})").as_dict()
    return check_provider_key(provider, ProviderKeyDocument.model_validate(raw)).as_dict()


# ================================================================================================
# Exports
# ================================================================================================

__all__ = [
    # Decorated functions (RECOMMENDED - ADR-0030)
    "model_inference",
    "model_stream",
    "embedding_generation",
    "image_generation",
    "provider_key_check",
    # Data classes
    "ModelInferenceData",
    "ModelStreamData",
    "EmbeddingData",
    "ImageGenerationData",
]
