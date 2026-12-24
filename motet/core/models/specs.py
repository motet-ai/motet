"""
Motet - Model Specifications

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-24

Description:
    Model specifications, capability definitions, and model registry.
    Defines what capabilities each model supports, pricing configuration,
    provenance, optional public release dates, the context window
    (`context_window_tokens`, which sizes a turn's history), and metadata about models.
    Includes GPT-6 Astra and GPT-6 Luna, DeepSeek-V4.1-Flash (pinned `deepseek-v4.1-flash`,
    floating `deepseek-flash`, plus V4 compatibility ids), Claude Fable 5.1,
    Opus 5.5, Sonnet 5.5 and Haiku 5.5, Grok 4.6, and Meta Muse Spark.
    tags eligible hosted chat models with CAP_PROMPT_CACHING.

Dependencies:
    - pydantic: Data validation for model specifications
    - typing: Type hints for registry structure
    - datetime.date: Optional released_at on ModelSpec

Usage:
    from motet.core.models.specs import ModelSpec, CAP_STREAM, MODEL_REGISTRY
    
    # Check model capabilities
    spec = MODEL_REGISTRY["openai"]["gpt-4o-mini"]
    if CAP_STREAM in spec.capabilities:
        print("Model supports streaming")
    
    # Create new model spec
    custom_spec = ModelSpec(
        provider="custom",
        name="my-model",
        capabilities={CAP_STREAM, CAP_TOOL_USE},
        max_output_tokens=4096,
        released_at=date(2026, 1, 15),
    )

Notes:
    - Capabilities are defined as constants for type safety
    - MODEL_REGISTRY is the source of truth for available models
    - Specs are immutable (frozen Pydantic models)
    - released_at is the provider's public launch date (best-effort); None = unknown
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple

from pydantic import BaseModel, Field

from ..cost.pricing import ModelPricing, PricingTier


# Capability constants
CAP_STREAM = "stream"
CAP_VISION = "vision"
CAP_TOOL_USE = "tool_use"
CAP_JSON_MODE = "json_mode"
CAP_SYSTEM_PROMPT = "system_prompt"
CAP_REASONING = "reasoning"
# ADR-0113: model can generate/return images (image output), not just accept them as input
CAP_IMAGE_GENERATION = "image_generation"
# ADR-0114: model supports grammar/schema-constrained (guaranteed-parseable) structured
# output: response_format json_schema, strict tools or responseSchema.
CAP_STRUCTURED_OUTPUT = "structured_output"
# ADR-0124: model participates in provider-side prompt caching (explicit breakpoints
# and/or automatic cache + optional prompt_cache_key affinity). Image-only
# models omit this; absence means caching policy is a no-op.
CAP_PROMPT_CACHING = "prompt_caching"


class ModelHosting(str, Enum):
    """Where inference runs — the data-egress fact.

    LOCAL models run on-prem / in-cluster, so request data never leaves the
    deployment's trust boundary. HOSTED_API models are served by a third party,
    so using them egresses data — a restriction concern independent of where the
    model was trained.
    """
    LOCAL = "local"
    HOSTED_API = "hosted_api"


class RestrictionTag(str, Enum):
    """Composable, normalized restriction-relevant attributes of a model.

    These are *facts*, not verdicts: each tag names a restriction concern the
    model carries. A deployment policy decides which tags are disqualifying (e.g.
    a defense profile forbids FOREIGN_ADVERSARY_ORIGIN; an air-gapped profile
    forbids DATA_EGRESS; an auditability profile forbids CLOSED_WEIGHTS). The gate
    that consumes these is a follow-on; this is storage only.

    This is the canonical machine surface for policy. The descriptive primitive
    fields on ``ModelProvenance`` (origin / open_weights / license / hosting) stay
    for humans/UI; tags are the normalized, enumerated form so a future gate keys
    on a stable vocabulary rather than re-deriving meaning from raw facts.
    """
    FOREIGN_ADVERSARY_ORIGIN = "foreign_adversary_origin"  # origin from a foreign-adversary nation (e.g. cn, ru, ir, kp)
    NON_US_ORIGIN = "non_us_origin"                          # any non-US origin (e.g. eu)
    DATA_EGRESS = "data_egress"                              # served via a third-party hosted API
    CLOSED_WEIGHTS = "closed_weights"                        # weights are not open / inspectable
    NON_COMMERCIAL_LICENSE = "non_commercial_license"        # license forbids commercial use
    EXPORT_CONTROLLED = "export_controlled"                  # subject to ITAR/EAR-style export control


class ModelProvenance(BaseModel):
    """
    Provenance facts about a model.

    Provenance is an *intrinsic fact* about a model (who trained it, under what
    license, where it is hosted, what restriction concerns it carries). Whether a
    given fact is *acceptable* for a deployment is a separate policy concern,
    enforced at routing/selection time — NOT in this registry. This model only
    records the facts; the gate is a follow-on.

    Pure facts only — no pre-baked acceptability verdict. Deployment policy
    composes acceptability from ``restrictions`` (forbid the tags it cares about).

    Attributes:
        origin: Region/country of the training organization (e.g. "us", "cn", "eu").
        vendor: Training organization / vendor (e.g. "Microsoft", "Google", "Alibaba").
        open_weights: Whether the model is distributed as open weights.
        license: License identifier (e.g. "MIT", "Gemma", "Apache-2.0", "Proprietary").
        hosting: Where inference runs (the data-egress fact); see ModelHosting.
        restrictions: Normalized set of restriction concerns the model carries
            (see RestrictionTag). Empty = no known restriction concerns.
        notes: Optional free-form provenance notes.
    """
    origin: str
    vendor: Optional[str] = None
    open_weights: bool = False
    license: Optional[str] = None
    hosting: ModelHosting = ModelHosting.HOSTED_API
    restrictions: FrozenSet[RestrictionTag] = Field(default_factory=frozenset)
    notes: Optional[str] = None

    model_config = {"frozen": True}


class ModelSpec(BaseModel):
    """
    Immutable specification for a model.
    
    Attributes:
        provider: Model provider name (e.g., "openai", "anthropic")
        name: Model identifier (e.g., "gpt-4o-mini")
        display_name: Optional user-friendly display name (e.g., "GPT-4o Mini")
        capabilities: Set of supported capabilities (e.g., CAP_STREAM, CAP_VISION)
        max_output_tokens: Maximum tokens the model can generate
        context_window_tokens: Longest prompt the model takes; None = not recorded
        base_url: Optional API base URL for this model (enables same model from different hosts)
        provenance: Optional origin/licensing facts; None = unknown provenance
        released_at: Optional public launch date; None = unknown / not yet recorded
    """
    provider: str
    name: str
    display_name: Optional[str] = None  # User-friendly name for UI (e.g., "GPT-4o Mini")
    capabilities: Set[str]
    max_output_tokens: int
    # The longest prompt the model takes, in tokens; None when the catalog does not record it. A conversation's
    # history is held to half of it (core.prepare_context).
    context_window_tokens: Optional[int] = None

    # Public provider launch date (calendar day). Used for recency sorting (e.g. live
    # adapter canaries). Best-effort — aliases share the parent model's date.
    # Prefer setting this on the ModelSpec constructor when adding models; the
    # registry-wide map below backfills existing entries.
    released_at: Optional[date] = None

    # ADR-0064: ModelSpec-driven routing (model registry chooses adapter/backend)
    #
    # - If `default_adapter` is set and that adapter exists in adapter_registry, model commands use it.
    default_adapter: Optional[str] = None
    default_model_settings: Optional[Dict[str, Any]] = None

    # ADR-0064: ModelSpec-driven adapter capability gating.
    #
    # Rationale:
    #     Some providers expose multiple protocols/adapters (e.g., OpenAI chat_completions vs responses).
    #     Not every model supports every protocol, so routing must enforce an allowlist per model.
    supported_adapters: Optional[List[str]] = None

    # ADR-0064: Provider-native built-in tools capability gating.
    #
    # Rationale:
    #     Provider built-ins (e.g., OpenAI web_search) are protocol/model dependent.
    #     We declare which built-in tool names a model can support so callers can safely intersect
    #     configuration policy (allowlists) with model capability.
    supported_builtin_tools: Optional[List[str]] = None

    # ADR-0018: Model pricing configuration.
    #
    # Rationale:
    #     Pricing stored in ModelSpec (single source of truth) rather than hardcoded in
    #     CostCalculator. Allows operational updates and tenant-specific overrides via
    #     ModelProfile.pricing_overrides.
    pricing: Optional[ModelPricing] = None

    # Optional API base URL for this model (OpenAI-compatible adapters).
    #
    # Rationale:
    #     When set, the adapter uses this endpoint instead of the provider default.
    #     Enables the same model to be served by different hosts (e.g. official Moonshot
    #     vs proxy or self-hosted) via separate registry entries or overrides.
    base_url: Optional[str] = None

    # ADR-0116: Model provenance metadata (origin / vendor / license / open-weights).
    #
    # Rationale:
    #     Records intrinsic provenance facts as the single source of truth so a future
    #     deployment-level policy can gate model selection for provenance-restricted
    #     (e.g. defense/DARPA) environments. Storage only for now; the gate is a
    #     follow-on. None = unknown provenance.
    provenance: Optional[ModelProvenance] = None

    model_config = {"frozen": True}


# Global model registry
# Maps provider -> model_name -> ModelSpec

def _openai_image_spec(name: str, display_name: str) -> "ModelSpec":
    """An OpenAI image model: image output through the Images API, one price for all."""
    return ModelSpec(
        provider="openai",
        name=name,
        display_name=display_name,
        capabilities={CAP_IMAGE_GENERATION},
        max_output_tokens=0,
        supported_adapters=["responses"],
        default_adapter="responses",
        pricing=ModelPricing(
            input_per_1k=Decimal("0.005"),
            output_per_1k=Decimal("0.03"),
            cache_read_discount_pct=Decimal("75.0"),
        ),
    )


MODEL_REGISTRY: Dict[str, Dict[str, ModelSpec]] = {
    "mock": {
        "mock-small": ModelSpec(
            provider="mock",
            name="mock-small",
            display_name="Mock Small",
            # Mock can emit ThinkingEvent and generate_images for contract/UI tests.
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_REASONING,
                CAP_IMAGE_GENERATION,
            },
            max_output_tokens=512,
            supported_adapters=["mock"],
            default_adapter="mock",
            supported_builtin_tools=[],
            pricing=None,  # Free (mock)
        ),
        # A bench's stand-in: plays the turn its ``bench-script:`` line states (model calls, tool calls, waits).
        "mock-script": ModelSpec(
            provider="mock",
            name="mock-script",
            display_name="Mock Script",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
            },
            max_output_tokens=8192,
            supported_adapters=["mock"],
            default_adapter="mock",
            supported_builtin_tools=[],
            pricing=None,  # Free (mock)
        ),
    },
    "openai": {
        # ADR-0113: image-generation models (image output, not chat). Routed to the
        # responses adapter, whose generate_images() targets the OpenAI Images API.
        # gpt-image-2.6-sunburst is the default. gpt-image-2 is deprecated and shuts
        # down Feb 10 2027; every earlier image model has shut down.
        # Per 1M tokens, the same for all three: text input $5.00, image output
        # $30.00, cached text input $1.25. The adapter reports one input count, so
        # an edit's source-image tokens ($8.00 per 1M) are priced at the text rate.
        "gpt-image-2.6-flare": _openai_image_spec("gpt-image-2.6-flare", "GPT Image 2.6 Flare"),
        "gpt-image-2.6-sunburst": _openai_image_spec("gpt-image-2.6-sunburst", "GPT Image 2.6 Sunburst"),
        "gpt-image-2": _openai_image_spec("gpt-image-2", "GPT Image 2"),
        "gpt-4o-mini": ModelSpec(
            provider="openai", 
            name="gpt-4o-mini",
            display_name="GPT-4o Mini",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION
            }, 
            max_output_tokens=16384,
            context_window_tokens=128_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00015"),
                output_per_1k=Decimal("0.0006"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
        "gpt-4o": ModelSpec(
            provider="openai", 
            name="gpt-4o",
            display_name="GPT-4o",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION
            }, 
            max_output_tokens=16384,
            context_window_tokens=128_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0025"),
                output_per_1k=Decimal("0.01"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
        # Current OpenAI models: 1.05M context, 128k max output, text+image in / text out.
        # Tool calling is Responses-only on 6.3 Astra and 6.2 Sol. reasoning.effort is
        # low..max; 6.1 Terra also takes none. Pricing per 1M (input / cached / output):
        # 6.3 Astra $8 / $0.40 / $40, 6.2 Sol $2 / $0.10 / $10, 6.1 Terra $1 / $0.05 / $5.
        "gpt-6.3-astra": ModelSpec(
            provider="openai",
            name="gpt-6.3-astra",
            display_name="GPT-6.3 Astra",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 12, 11),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.008"),
                output_per_1k=Decimal("0.04"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.04"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.016"),
                        output_per_1k=Decimal("0.06"),
                        cache_write_per_1k=Decimal("0.02"),
                    ),
                ),
            ),
        ),
        "gpt-6.2-sol": ModelSpec(
            provider="openai",
            name="gpt-6.2-sol",
            display_name="GPT-6.2 Sol",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 11, 17),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.01"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.0025"),
                reasoning_per_1k=Decimal("0.01"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.015"),
                        cache_write_per_1k=Decimal("0.005"),
                    ),
                ),
            ),
        ),
        "gpt-6.1-terra": ModelSpec(
            provider="openai",
            name="gpt-6.1-terra",
            display_name="GPT-6.1 Terra",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 10, 26),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.001"),
                output_per_1k=Decimal("0.005"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.00125"),
                reasoning_per_1k=Decimal("0.005"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.002"),
                        output_per_1k=Decimal("0.0075"),
                        cache_write_per_1k=Decimal("0.0025"),
                    ),
                ),
            ),
        ),
        # GPT-6 Astra — earlier flagship (GA September 3, 2026).
        # 1.05M context, 128k max output, text+image in / text out.
        # Responses default (tool calling is Responses-only); Chat Completions fallback
        # for non-tool calls. reasoning.effort: low|medium|high|xhigh|max (Responses).
        # Pricing per 1M: $10 input / $1 cached / $12.50 cache write / $50 output.
        # Requests over 272K input tokens use higher documented rates (not encoded here).
        "gpt-6-astra": ModelSpec(
            provider="openai",
            name="gpt-6-astra",
            display_name="GPT-6 Astra",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 9, 3),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.01"),
                output_per_1k=Decimal("0.05"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.0125"),
                reasoning_per_1k=Decimal("0.05"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.02"),
                        output_per_1k=Decimal("0.075"),
                        cache_write_per_1k=Decimal("0.025"),
                    ),
                ),
            ),
        ),
        # GPT-6 Luna — the GPT-6 generation's low-cost tier (GA September 22, 2026).
        # 1.05M context, 128k max output, text+image in / text out; reasoning.effort
        # none|low|medium (default)|high|xhigh|max. Responses default (Chat Completions
        # takes function calls only at effort none).
        # Pricing per 1M: $0.10 input / $0.01 cached / $0.125 cache write / $0.50 output.
        "gpt-6-luna": ModelSpec(
            provider="openai",
            name="gpt-6-luna",
            display_name="GPT-6 Luna",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 9, 22),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0001"),
                output_per_1k=Decimal("0.0005"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.000125"),
                reasoning_per_1k=Decimal("0.0005"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.0002"),
                        output_per_1k=Decimal("0.00075"),
                        cache_write_per_1k=Decimal("0.00025"),
                    ),
                ),
            ),
        ),
        # GPT-5.6 family — previous OpenAI generation (GA July 9, 2026): Sol (flagship),
        # Terra (balanced), Luna (cost-efficient). All tiers: 1.05M context, 128k max
        # output, multimodal + reasoning-effort. Alias "gpt-5.6" routes to Sol.
        # Pricing per 1M: Sol $5/$30, Terra $2/$12, Luna $0.20/$1.20; cache reads -90%; 2x input and 1.5x output above 272K.
        "gpt-5.6-sol": ModelSpec(
            provider="openai",
            name="gpt-5.6-sol",
            display_name="GPT-5.6 Sol",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 7, 9),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.03"),
                cache_read_discount_pct=Decimal("90.0"),
                reasoning_per_1k=Decimal("0.03"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.01"),
                        output_per_1k=Decimal("0.045"),
                    ),
                ),
            ),
        ),
        # Alias: OpenAI routes "gpt-5.6" to the Sol tier.
        "gpt-5.6": ModelSpec(
            provider="openai",
            name="gpt-5.6-sol",
            display_name="GPT-5.6 (Sol)",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 7, 9),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.03"),
                cache_read_discount_pct=Decimal("90.0"),
                reasoning_per_1k=Decimal("0.03"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.01"),
                        output_per_1k=Decimal("0.045"),
                    ),
                ),
            ),
        ),
        "gpt-5.6-terra": ModelSpec(
            provider="openai",
            name="gpt-5.6-terra",
            display_name="GPT-5.6 Terra",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 7, 9),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.012"),
                cache_read_discount_pct=Decimal("90.0"),
                reasoning_per_1k=Decimal("0.012"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.018"),
                    ),
                ),
            ),
        ),
        "gpt-5.6-luna": ModelSpec(
            provider="openai",
            name="gpt-5.6-luna",
            display_name="GPT-5.6 Luna",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            released_at=date(2026, 7, 9),
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0002"),
                output_per_1k=Decimal("0.0012"),
                cache_read_discount_pct=Decimal("90.0"),
                reasoning_per_1k=Decimal("0.0012"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.0004"),
                        output_per_1k=Decimal("0.0018"),
                    ),
                ),
            ),
        ),
        # GPT-5.5 family — previous OpenAI flagship (released April 2026).
        # Uses existing openai responses/chat_completions adapters unchanged.
        # Pricing: $5/$30 per 1M tokens; cached input is $0.50 per 1M tokens.
        "gpt-5.5": ModelSpec(
            provider="openai",
            name="gpt-5.5",
            display_name="GPT-5.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=128000,
            context_window_tokens=1_050_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.03"),
                cache_read_discount_pct=Decimal("90.0"),
                reasoning_per_1k=Decimal("0.03"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.01"),
                        output_per_1k=Decimal("0.045"),
                    ),
                ),
            ),
        ),
        # GPT-5.4 family — previous OpenAI flagship (released March 5, 2026).
        # Uses existing openai responses/chat_completions adapters unchanged.
        # Pricing: $2.50/$15 per 1M tokens (flagship), $0.75/$3 (mini), $0.20/$0.80 (nano).
        "gpt-5.4": ModelSpec(
            provider="openai",
            name="gpt-5.4",
            display_name="GPT-5.4",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=32768,
            context_window_tokens=1_050_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0025"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("50.0"),
                reasoning_per_1k=Decimal("0.015"),
                # Above 272K prompt tokens OpenAI prices the whole request at 2x input and 1.5x output.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=272_000,
                        input_per_1k=Decimal("0.005"),
                        output_per_1k=Decimal("0.0225"),
                    ),
                ),
            ),
        ),
        "gpt-5.4-mini": ModelSpec(
            provider="openai",
            name="gpt-5.4-mini",
            display_name="GPT-5.4 Mini",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
            },
            max_output_tokens=16384,
            context_window_tokens=272_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00075"),
                output_per_1k=Decimal("0.003"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
        "gpt-5.4-nano": ModelSpec(
            provider="openai",
            name="gpt-5.4-nano",
            display_name="GPT-5.4 Nano",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
            },
            max_output_tokens=8192,
            context_window_tokens=272_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0002"),
                output_per_1k=Decimal("0.0008"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
        "gpt-5.2": ModelSpec(
            provider="openai", 
            name="gpt-5.2",
            display_name="GPT-5.2",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION, 
                CAP_REASONING
            }, 
            max_output_tokens=16384,
            context_window_tokens=400_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.02"),
                cache_read_discount_pct=Decimal("50.0"),
                reasoning_per_1k=Decimal("0.02"),
            ),
        ),
        "gpt-5.1": ModelSpec(
            provider="openai", 
            name="gpt-5.1",
            display_name="GPT-5.1",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION, 
                CAP_REASONING
            }, 
            max_output_tokens=16384,
            context_window_tokens=400_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.004"),
                output_per_1k=Decimal("0.016"),
                cache_read_discount_pct=Decimal("50.0"),
                reasoning_per_1k=Decimal("0.016"),
            ),
        ),
        "gpt-4.1": ModelSpec(
            provider="openai", 
            name="gpt-4.1",
            display_name="GPT-4.1",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION
            }, 
            max_output_tokens=16384,
            context_window_tokens=1_047_576,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.008"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
        "gpt-4.1-mini": ModelSpec(
            provider="openai", 
            name="gpt-4.1-mini",
            display_name="GPT-4.1 Mini",
            capabilities={
                CAP_STREAM, 
                CAP_SYSTEM_PROMPT, 
                CAP_TOOL_USE, 
                CAP_JSON_MODE, 
                CAP_VISION
            }, 
            max_output_tokens=16384,
            context_window_tokens=1_047_576,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["openai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0004"),
                output_per_1k=Decimal("0.0016"),
                cache_read_discount_pct=Decimal("50.0"),
            ),
        ),
    },
    "anthropic": {
        # NOTE: Anthropic model availability is account-dependent. The canonical model IDs below
        # are those returned by Anthropic's Models API (`GET /v1/models`) for at least one
        # real key we validated in Docker integration tests.
        #
        # Current models (October 2026) — source: platform.claude.com/docs/about-claude/models
        # and GET /v1/models (validated against a live key on 2026-10-11):
        #   claude-fable-5-1  — top end for long-horizon agents (thinking always on)
        #   claude-opus-5-5   — current Opus (thinking always on; effort default medium)
        #   claude-sonnet-5-5 — current balanced (thinking off is between_tools)
        #   claude-haiku-5-5  — current fastest (thinking on by default; effort default medium)
        # Previous: claude-fable-5, claude-opus-5, claude-sonnet-5, claude-haiku-4-5-20251001.
        # claude-mythos-5 / -5-1 exist but are restricted (Project Glasswing) — intentionally unlisted.
        # Extended output: Opus 4.7+/Sonnet 4.6+ support up to 300k output tokens
        #   via the `output-300k-2026-03-24` beta header on the Message Batches API.

        # Cache writes on every Anthropic model (and on Haiku 5.5's long-prompt card):
        # 5-minute writes at 1.25x the input rate (cache_write_per_1k), 1-hour writes at
        # 2x (cache_write_1h_per_1k). Cache reads are cache_read_discount_pct off input.
        # ── Current generation (5-series) ────────────────────────────────────────
        # Fable 5 (Jun 7, 2026): 1M context, 128k output, adaptive thinking always on.
        # Pricing: $10/M input, $50/M output.
        "claude-fable-5": ModelSpec(
            provider="anthropic",
            name="claude-fable-5",
            display_name="Claude Fable 5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 6, 7),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.01"),
                output_per_1k=Decimal("0.05"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.0125"),
                cache_write_1h_per_1k=Decimal("0.02"),
                reasoning_per_1k=Decimal("0.05"),
            ),
        ),
        # Opus 5 (Jul 24, 2026): 1M context (default=max), 128k output, adaptive thinking
        # on by default. Effort ladder: low/medium/high/xhigh/max (API default high).
        # Disabling thinking requires effort high or below (xhigh/max + disabled → 400).
        # Pricing: $5/M input, $25/M output (same as Opus 4.8).
        "claude-opus-5": ModelSpec(
            provider="anthropic",
            name="claude-opus-5",
            display_name="Claude Opus 5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 7, 24),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.025"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00625"),
                cache_write_1h_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.025"),
            ),
        ),
        # Opus 4.8 (May 28, 2026): previous Opus; 1M context, 128k output, adaptive thinking.
        # Pricing: $5/M input, $25/M output. Prefer claude-opus-5 for new work.
        "claude-opus-4-8": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-8",
            display_name="Claude Opus 4.8",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 5, 28),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.025"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00625"),
                cache_write_1h_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.025"),
            ),
        ),
        # Convenience alias matching dot-notation convention
        "claude-opus-4.8": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-8",
            display_name="Claude Opus 4.8",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 5, 28),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.025"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00625"),
                cache_write_1h_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.025"),
            ),
        ),
        # Sonnet 5 (Jun 29, 2026): 1M context, 128k output, adaptive thinking.
        # Pricing: $3/M input, $15/M output (intro $2/$10 through 2026-08-31 not encoded).
        "claude-sonnet-5": ModelSpec(
            provider="anthropic",
            name="claude-sonnet-5",
            display_name="Claude Sonnet 5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 6, 29),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.003"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00375"),
                cache_write_1h_per_1k=Decimal("0.006"),
                reasoning_per_1k=Decimal("0.015"),
            ),
        ),

        # ── 5.6 / 5.2 generation ──────────────────────────────────────────────────
        # All three: 1M context, 128k output, thinking always on (disabled,
        # between_tools and budget_tokens → 400), forced tool_choice any/tool → 400,
        # and a failed thinking prefix check is a 400 unless the request says otherwise.
        # Effort default: high on Fable 5.2, medium on Opus 5.6 and Sonnet 5.6.
        # Pricing per 1M: Fable $8/$40 (cache reads $0.20), Opus $4/$20 ($0.20),
        # Sonnet $2/$10 ($0.10).
        "claude-fable-5-2": ModelSpec(
            provider="anthropic",
            name="claude-fable-5-2",
            display_name="Claude Fable 5.2",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 11, 9),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.008"),
                output_per_1k=Decimal("0.04"),
                cache_read_discount_pct=Decimal("97.5"),
                cache_write_per_1k=Decimal("0.01"),
                cache_write_1h_per_1k=Decimal("0.016"),
                reasoning_per_1k=Decimal("0.04"),
            ),
        ),
        "claude-opus-5-6": ModelSpec(
            provider="anthropic",
            name="claude-opus-5-6",
            display_name="Claude Opus 5.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 12, 21),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.004"),
                output_per_1k=Decimal("0.02"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.005"),
                cache_write_1h_per_1k=Decimal("0.008"),
                reasoning_per_1k=Decimal("0.02"),
            ),
        ),
        "claude-sonnet-5-6": ModelSpec(
            provider="anthropic",
            name="claude-sonnet-5-6",
            display_name="Claude Sonnet 5.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 12, 21),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.01"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.0025"),
                cache_write_1h_per_1k=Decimal("0.004"),
                reasoning_per_1k=Decimal("0.01"),
            ),
        ),
        # ── 5.5 / 5.1 generation ──────────────────────────────────────────────────
        # All four: 1M context, 128k output, adaptive thinking on by default, no
        # temperature/top_p/top_k, no assistant prefill, `refusal` stop reason.
        # Dates and limits from GET /v1/models (2026-10-11).
        # Fable 5.1 (Aug 28, 2026): successor to Fable 5. Thinking always on (disabled and
        # budget_tokens → 400); forced tool_choice any/tool → 400.
        # Pricing: $10/M input, $50/M output, cache reads $0.25/M.
        "claude-fable-5-1": ModelSpec(
            provider="anthropic",
            name="claude-fable-5-1",
            display_name="Claude Fable 5.1",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 8, 28),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.01"),
                output_per_1k=Decimal("0.05"),
                cache_read_discount_pct=Decimal("97.5"),
                cache_write_per_1k=Decimal("0.0125"),
                cache_write_1h_per_1k=Decimal("0.02"),
                reasoning_per_1k=Decimal("0.05"),
            ),
        ),
        # Opus 5.5 (Sep 21, 2026): successor to Opus 5. Thinking always on (disabled → 400
        # at every effort); effort is the only control, API default medium. Forced
        # tool_choice any/tool → 400.
        # Pricing: $4/M input, $20/M output, cache reads $0.20/M.
        "claude-opus-5-5": ModelSpec(
            provider="anthropic",
            name="claude-opus-5-5",
            display_name="Claude Opus 5.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 9, 21),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.004"),
                output_per_1k=Decimal("0.02"),
                cache_read_discount_pct=Decimal("95.0"),
                cache_write_per_1k=Decimal("0.005"),
                cache_write_1h_per_1k=Decimal("0.008"),
                reasoning_per_1k=Decimal("0.02"),
            ),
        ),
        # Sonnet 5.5 (Sep 28, 2026): successor to Sonnet 5. disabled → 400; thinking off is
        # {type: between_tools} at effort high or below. Effort default high. Forced
        # tool_choice any/tool → 400.
        # Pricing: $2/M input, $10/M output, cache reads $0.20/M.
        "claude-sonnet-5-5": ModelSpec(
            provider="anthropic",
            name="claude-sonnet-5-5",
            display_name="Claude Sonnet 5.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 9, 28),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.01"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.0025"),
                cache_write_1h_per_1k=Decimal("0.004"),
                reasoning_per_1k=Decimal("0.01"),
            ),
        ),
        # Haiku 5.5 (Oct 7, 2026): successor to Haiku 4.5. Adaptive thinking on by default;
        # disabled accepted at effort high or below; effort default medium. Forced
        # tool_choice accepted (the call then skips thinking).
        # Pricing: $0.10/M input, $0.50/M output for prompts up to 100K tokens (cache
        # reads and writes included); $0.50/$2.50 above that (prompt_tiers).
        "claude-haiku-5-5": ModelSpec(
            provider="anthropic",
            name="claude-haiku-5-5",
            display_name="Claude Haiku 5.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            released_at=date(2026, 10, 7),
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0001"),
                output_per_1k=Decimal("0.0005"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.000125"),
                cache_write_1h_per_1k=Decimal("0.0002"),
                reasoning_per_1k=Decimal("0.0005"),
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=100_000,
                        input_per_1k=Decimal("0.0005"),
                        output_per_1k=Decimal("0.0025"),
                        cache_write_per_1k=Decimal("0.000625"),
                        cache_write_1h_per_1k=Decimal("0.001"),
                    ),
                ),
            ),
        ),

        # ── Previous flagship (consider migrating to Opus 5) ─────────────────────
        # Released April 16, 2026. Major vision upgrade: 98.5% visual acuity (up from 54.5%),
        # 3x image resolution (3.75MP / 2,576px long edge), -21% document reasoning errors.
        # DocVQA 94.8%, ChartQA 86.9%, MMMU 72.1%. Max output 128k tokens (sync Messages API);
        # up to 300k via output-300k-2026-03-24 beta header on Message Batches API.
        # Pricing: $5/M input, $25/M output.
        "claude-opus-4-7": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-7",
            display_name="Claude Opus 4.7",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.025"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00625"),
                cache_write_1h_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.025"),
            ),
        ),
        # Convenience alias matching dot-notation convention
        "claude-opus-4.7": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-7",
            display_name="Claude Opus 4.7",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=128000,
            context_window_tokens=1_000_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.005"),
                output_per_1k=Decimal("0.025"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00625"),
                cache_write_1h_per_1k=Decimal("0.01"),
                reasoning_per_1k=Decimal("0.025"),
            ),
        ),

        # ── Current balanced ─────────────────────────────────────────────────────
        # Released Feb 17, 2026. Approaches Opus 4.6 on OfficeQA (enterprise document reading).
        # MMMU-Pro 74.5-75.6%, OSWorld 72.5%. 1M context, 64k max output.
        # Pricing: $3/M input, $15/M output.
        "claude-sonnet-4-6": ModelSpec(
            provider="anthropic",
            name="claude-sonnet-4-6",
            display_name="Claude Sonnet 4.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=64000,
            context_window_tokens=1_000_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.003"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00375"),
                cache_write_1h_per_1k=Decimal("0.006"),
                reasoning_per_1k=Decimal("0.015"),
            ),
        ),
        # Convenience alias
        "claude-sonnet-4.6": ModelSpec(
            provider="anthropic",
            name="claude-sonnet-4-6",
            display_name="Claude Sonnet 4.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=64000,
            context_window_tokens=1_000_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.003"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.00375"),
                cache_write_1h_per_1k=Decimal("0.006"),
                reasoning_per_1k=Decimal("0.015"),
            ),
        ),

        # ── Previous flagship, still available (consider migrating to 4.7) ───────
        "claude-opus-4-6": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-6",
            display_name="Claude Opus 4.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=16000,
            context_window_tokens=1_000_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.015"),
                output_per_1k=Decimal("0.075"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.01875"),
                cache_write_1h_per_1k=Decimal("0.03"),
                reasoning_per_1k=Decimal("0.075"),
            ),
        ),

        "claude-haiku-4-5-20251001": ModelSpec(
            provider="anthropic",
            name="claude-haiku-4-5-20251001",
            display_name="Claude Haiku 4.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
            },
            max_output_tokens=8192,
            context_window_tokens=200_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0008"),
                output_per_1k=Decimal("0.004"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.001"),
                cache_write_1h_per_1k=Decimal("0.0016"),
            ),
        ),
        "claude-opus-4-5-20251101": ModelSpec(
            provider="anthropic",
            name="claude-opus-4-5-20251101",
            display_name="Claude Opus 4.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=8192,
            context_window_tokens=200_000,
            supported_adapters=["messages"],
            default_adapter="messages",
            supported_builtin_tools=["anthropic.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.015"),
                output_per_1k=Decimal("0.075"),
                cache_read_discount_pct=Decimal("90.0"),
                cache_write_per_1k=Decimal("0.01875"),
                cache_write_1h_per_1k=Decimal("0.03"),
                reasoning_per_1k=Decimal("0.075"),
            ),
        ),
    },
    "moonshot": {
        # Moonshot AI (Kimi) - Uses dedicated MoonshotChatCompletionsAdapter
        # Handles reasoning_content replay, thinking{} / reasoning_effort, temperature
        # Credentials: vault key "moonshot" or config moonshot_api_key
        # Live catalog (platform.kimi.ai, Aug 2026+): k3, k2.7-code(+highspeed), k2.6.
        # Retired Aug 31 2026: kimi-k2.5, moonshot-v1*. Retired May 25 2026: older kimi-k2*.
        # General-purpose K2.6: 256k context, vision, toggleable thinking{}.
        "kimi-k2.6": ModelSpec(
            provider="moonshot",
            name="kimi-k2.6",
            display_name="Kimi K2.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=256_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            # Formula web_search being updated; use core.web_search / MCP until stable.
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00095"),
                output_per_1k=Decimal("0.004"),
                cache_read_discount_pct=Decimal("83.16"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
        # Coding-specialized K2.7: 256k context, vision, always-on thinking (cannot disable).
        "kimi-k2.7-code": ModelSpec(
            provider="moonshot",
            name="kimi-k2.7-code",
            display_name="Kimi K2.7 Code",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=256_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00095"),
                output_per_1k=Decimal("0.004"),
                cache_read_discount_pct=Decimal("80.0"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
        # Same weights as k2.7-code with higher output throughput (~180 tok/s).
        "kimi-k2.7-code-highspeed": ModelSpec(
            provider="moonshot",
            name="kimi-k2.7-code-highspeed",
            display_name="Kimi K2.7 Code Highspeed",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=256_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0019"),
                output_per_1k=Decimal("0.008"),
                cache_read_discount_pct=Decimal("80.0"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
        # Kimi K3 flagship: 1M context, native vision, always-on thinking via
        # top-level reasoning_effort (low|high|max). Chat Completions only.
        "kimi-k3": ModelSpec(
            provider="moonshot",
            name="kimi-k3",
            display_name="Kimi K3",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=1_000_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.003"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
        # Kimi K3.1 Pro: the K3 request shape. $2 / $0.20 cached / $10 per 1M;
        # Highspeed is $4 / $0.20 cached / $20.
        "kimi-k3.1-pro": ModelSpec(
            provider="moonshot",
            name="kimi-k3.1-pro",
            display_name="Kimi K3.1 Pro",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=1_000_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.01"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
        "kimi-k3.1-pro-highspeed": ModelSpec(
            provider="moonshot",
            name="kimi-k3.1-pro-highspeed",
            display_name="Kimi K3.1 Pro Highspeed",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=1_000_000,
            supported_adapters=["chat_completions"],
            default_adapter="chat_completions",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.004"),
                output_per_1k=Decimal("0.02"),
                cache_read_discount_pct=Decimal("95.0"),
            ),
            base_url="https://api.moonshot.ai/v1",
        ),
    },
    "xai": {
        # SpaceXAI / xAI Grok via OpenAI-compatible Responses API (ADR-0122).
        # Credentials: vault key "xai" or config xai_api_key (MOTET_XAI_API_KEY).
        "grok-4.5": ModelSpec(
            provider="xai",
            name="grok-4.5",
            display_name="Grok 4.5",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=500_000,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["xai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.006"),
                cache_read_discount_pct=Decimal("85.0"),
                # From 200K prompt tokens xAI bills every token of the request at the higher rate.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=199_999,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.012"),
                    ),
                ),
            ),
            base_url="https://api.x.ai/v1",
        ),
        # Grok 4.6 (2026-08-12): 500k context, text+image in / text out, always-on
        # reasoning (low|medium|high|xhigh; API default high). Same Responses path
        # and Motet reasoning policy as 4.5 (adapter forces medium unless set).
        # Pricing: $2 / $0.50 cached / $6 per 1M tokens below 200k prompt tokens.
        "grok-4.6": ModelSpec(
            provider="xai",
            name="grok-4.6",
            display_name="Grok 4.6",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=500_000,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["xai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.006"),
                cache_read_discount_pct=Decimal("75.0"),
                # From 200K prompt tokens xAI bills every token of the request at the higher rate.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=199_999,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.012"),
                    ),
                ),
            ),
            base_url="https://api.x.ai/v1",
            released_at=date(2026, 8, 12),
        ),
        # Grok 4.7: same context, prices and reasoning rungs as 4.6, on the same path.
        "grok-4.7": ModelSpec(
            provider="xai",
            name="grok-4.7",
            display_name="Grok 4.7",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=500_000,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["xai.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.006"),
                cache_read_discount_pct=Decimal("75.0"),
                # From 200K prompt tokens xAI bills every token of the request at the higher rate.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=199_999,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.012"),
                    ),
                ),
            ),
            base_url="https://api.x.ai/v1",
            released_at=date(2026, 9, 1),
        ),
    },
    "meta": {
        # Meta Model API — Muse Spark via OpenAI-compatible Responses.
        # Credentials: vault key "meta" or config meta_api_key
        # (MOTET_META_API_KEY).
        # See https://ai.developer.meta.com/docs/models
        # Standard-tier pricing only; contributor (train-on-your-data) is not registered.
        "muse-spark-1.1": ModelSpec(
            provider="meta",
            name="muse-spark-1.1",
            display_name="Muse Spark 1.1",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=500_000,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["meta.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00125"),
                output_per_1k=Decimal("0.00425"),
                cache_read_discount_pct=Decimal("88.0"),
            ),
            base_url="https://api.meta.ai/v1",
            released_at=date(2026, 7, 1),
        ),
        "muse-spark-1.2": ModelSpec(
            provider="meta",
            name="muse-spark-1.2",
            display_name="Muse Spark 1.2",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=1_048_576,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["meta.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00125"),
                output_per_1k=Decimal("0.00425"),
                cache_read_discount_pct=Decimal("88.0"),
            ),
            base_url="https://api.meta.ai/v1",
            released_at=date(2026, 8, 5),
        ),
        "muse-spark-1.3": ModelSpec(
            provider="meta",
            name="muse-spark-1.3",
            display_name="Muse Spark 1.3",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=131072,
            context_window_tokens=1_048_576,
            supported_adapters=["responses"],
            default_adapter="responses",
            supported_builtin_tools=["meta.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00125"),
                output_per_1k=Decimal("0.00425"),
                cache_read_discount_pct=Decimal("88.0"),
            ),
            base_url="https://api.meta.ai/v1",
            released_at=date(2026, 9, 2),
        ),
    },
    "deepseek": {
        # DeepSeek-V4.1-Flash via Responses (default; builtin web_search) with Chat
        # Completions fallback. Credentials: vault key "deepseek" or config
        # deepseek_api_key (MOTET_DEEPSEEK_API_KEY).
        # See https://api-docs.deepseek.com/ — wire id is floating `deepseek-flash`.
        # Motet registry: pin the generation (`deepseek-v4.1-flash`); keep
        # `deepseek-flash` as a floating alias to current Flash (same pattern as
        # Claude convenience aliases / Gemini versioned ids).
        # Pricing: off-peak per-1M → per-1k (peak is 2×; specs use off-peak).
        # Cache-hit $0.003 / miss $0.15 / output $0.60 per 1M → 98% cache discount.
        "deepseek-v4.1-flash": ModelSpec(
            provider="deepseek",
            name="deepseek-flash",
            display_name="DeepSeek V4.1 Flash",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=384000,
            context_window_tokens=1_000_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["deepseek.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00015"),
                output_per_1k=Decimal("0.0006"),
                cache_read_discount_pct=Decimal("98.0"),
            ),
            base_url="https://api.deepseek.com",
            provenance=ModelProvenance(
                origin="cn",
                vendor="DeepSeek",
                open_weights=True,
                license="MIT",
                hosting=ModelHosting.HOSTED_API,
                restrictions=frozenset({
                    RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
                    RestrictionTag.NON_US_ORIGIN,
                    RestrictionTag.DATA_EGRESS,
                }),
                notes="DeepSeek-V4.1-Flash; MIT open weights; wire id deepseek-flash.",
            ),
        ),
        # Floating "current Flash" alias — retarget when a newer Flash ships.
        "deepseek-flash": ModelSpec(
            provider="deepseek",
            name="deepseek-flash",
            display_name="DeepSeek Flash",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=384000,
            context_window_tokens=1_000_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["deepseek.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00015"),
                output_per_1k=Decimal("0.0006"),
                cache_read_discount_pct=Decimal("98.0"),
            ),
            base_url="https://api.deepseek.com",
            provenance=ModelProvenance(
                origin="cn",
                vendor="DeepSeek",
                open_weights=True,
                license="MIT",
                hosting=ModelHosting.HOSTED_API,
                restrictions=frozenset({
                    RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
                    RestrictionTag.NON_US_ORIGIN,
                    RestrictionTag.DATA_EGRESS,
                }),
                notes="Floating current Flash (V4.1); retarget when DeepSeek ships a newer Flash.",
            ),
        ),
        # Retired V4 Flash id — DeepSeek routes to V4.1-Flash at Flash rates.
        "deepseek-v4-flash": ModelSpec(
            provider="deepseek",
            name="deepseek-flash",
            display_name="DeepSeek V4.1 Flash",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=384000,
            context_window_tokens=1_000_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["deepseek.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00015"),
                output_per_1k=Decimal("0.0006"),
                cache_read_discount_pct=Decimal("98.0"),
            ),
            base_url="https://api.deepseek.com",
            provenance=ModelProvenance(
                origin="cn",
                vendor="DeepSeek",
                open_weights=True,
                license="MIT",
                hosting=ModelHosting.HOSTED_API,
                restrictions=frozenset({
                    RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
                    RestrictionTag.NON_US_ORIGIN,
                    RestrictionTag.DATA_EGRESS,
                }),
                notes="Compatibility id; wire name deepseek-flash (V4.1-Flash).",
            ),
        ),
        # V4 Pro. Off-peak per 1M: $0.66 / $0.022 cached / $1.98 (peak is 2×).
        "deepseek-v4-pro": ModelSpec(
            provider="deepseek",
            name="deepseek-v4-pro",
            display_name="DeepSeek V4 Pro",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_REASONING,
                CAP_VISION,
            },
            max_output_tokens=384000,
            context_window_tokens=1_000_000,
            supported_adapters=["responses", "chat_completions"],
            default_adapter="responses",
            supported_builtin_tools=["deepseek.web_search"],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00066"),
                output_per_1k=Decimal("0.00198"),
                cache_read_discount_pct=Decimal("96.67"),
            ),
            base_url="https://api.deepseek.com",
            provenance=ModelProvenance(
                origin="cn",
                vendor="DeepSeek",
                open_weights=True,
                license="MIT",
                hosting=ModelHosting.HOSTED_API,
                restrictions=frozenset({
                    RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
                    RestrictionTag.NON_US_ORIGIN,
                    RestrictionTag.DATA_EGRESS,
                }),
                notes="DeepSeek-V4-Pro; MIT open weights.",
            ),
        ),
    },
    "gemini": {
        # Native generateContent API via GeminiGenerateContentAdapter (google-genai).
        # Model IDs match Google AI Studio / Gemini API (see https://ai.google.dev/gemini-api/docs/models).
        # Preview IDs change over time; update `name` when Google renames or promotes models.
        "gemini-4-carbon": ModelSpec(
            provider="gemini",
            name="gemini-4-carbon",
            display_name="Gemini 4 Carbon",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.004"),
                output_per_1k=Decimal("0.02"),
                cache_read_discount_pct=Decimal("95.0"),
            ),
        ),
        "gemini-4-neon": ModelSpec(
            provider="gemini",
            name="gemini-4-neon",
            display_name="Gemini 4 Neon",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.003"),
                output_per_1k=Decimal("0.015"),
                cache_read_discount_pct=Decimal("95.0"),
            ),
        ),
        "gemini-4-hydrogen": ModelSpec(
            provider="gemini",
            name="gemini-4-hydrogen",
            display_name="Gemini 4 Hydrogen",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0015"),
                output_per_1k=Decimal("0.0075"),
                cache_read_discount_pct=Decimal("95.0"),
            ),
        ),
        "gemini-helium": ModelSpec(
            provider="gemini",
            name="gemini-helium",
            display_name="Gemini Helium",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0015"),
                output_per_1k=Decimal("0.0075"),
                cache_read_discount_pct=Decimal("95.0"),
            ),
        ),
        # Flash list price from 2027-01-01.
        "gemini-3.8-flash": ModelSpec(
            provider="gemini",
            name="gemini-3.8-flash",
            display_name="Gemini 3.8 Flash",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0015"),
                output_per_1k=Decimal("0.0075"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
        ),
        "gemini-3.6-flash": ModelSpec(
            provider="gemini",
            name="gemini-3.6-flash",
            display_name="Gemini 3.6 Flash",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0015"),
                output_per_1k=Decimal("0.0075"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
        ),
        "gemini-3.5-flash-lite": ModelSpec(
            provider="gemini",
            name="gemini-3.5-flash-lite",
            display_name="Gemini 3.5 Flash-Lite",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0003"),
                output_per_1k=Decimal("0.0025"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
        ),
        "gemini-3.1-flash-lite": ModelSpec(
            provider="gemini",
            name="gemini-3.1-flash-lite",
            display_name="Gemini 3.1 Flash-Lite",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.00025"),
                output_per_1k=Decimal("0.0015"),
                cache_read_discount_pct=Decimal("90.0"),
            ),
        ),
        "gemini-2.5-flash-lite": ModelSpec(
            provider="gemini",
            name="gemini-2.5-flash-lite",
            display_name="Gemini 2.5 Flash-Lite",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0001"),
                output_per_1k=Decimal("0.0004"),
            ),
        ),
        "gemini-3-flash-preview": ModelSpec(
            provider="gemini",
            name="gemini-3-flash-preview",
            display_name="Gemini 3 Flash (Preview)",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.0005"),
                output_per_1k=Decimal("0.003"),
            ),
        ),
        "gemini-3.1-pro-preview": ModelSpec(
            provider="gemini",
            name="gemini-3.1-pro-preview",
            display_name="Gemini 3.1 Pro (Preview)",
            capabilities={
                CAP_STREAM,
                CAP_SYSTEM_PROMPT,
                CAP_TOOL_USE,
                CAP_JSON_MODE,
                CAP_VISION,
                CAP_REASONING,
            },
            max_output_tokens=65536,
            context_window_tokens=1_048_576,
            supported_adapters=["generate_content"],
            default_adapter="generate_content",
            supported_builtin_tools=[],
            pricing=ModelPricing(
                input_per_1k=Decimal("0.002"),
                output_per_1k=Decimal("0.012"),
                # Above 200K prompt tokens Google charges the higher tier.
                prompt_tiers=(
                    PricingTier(
                        above_prompt_tokens=200_000,
                        input_per_1k=Decimal("0.004"),
                        output_per_1k=Decimal("0.018"),
                    ),
                ),
            ),
        ),
    },
}


# ADR-0116: Provider-default provenance for hosted/cloud models.
#
# Cloud provenance is uniform per provider (every OpenAI model is US/OpenAI, etc.),
# so we record cloud provenance once
# per provider and apply it to any spec that does not already declare its own,
# which also auto-covers future cloud models.
#
# Important: for hosted APIs, acceptability in a provenance-restricted deployment
# is dominated by *data egress* (your data leaves the trust boundary to a third
# party), not just model origin. So US-origin cloud models are NOT marked
# restricted_ok=True; they are left undecided
# (None) for a future deployment policy/operator to resolve. The actual gate is a
# follow-on (ADR-0116); this is storage only.
_PROVIDER_DEFAULT_PROVENANCE: Dict[str, ModelProvenance] = {
    "openai": ModelProvenance(
        origin="us",
        vendor="OpenAI",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({RestrictionTag.DATA_EGRESS, RestrictionTag.CLOSED_WEIGHTS}),
        notes="US-origin hosted API; closed weights.",
    ),
    "anthropic": ModelProvenance(
        origin="us",
        vendor="Anthropic",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({RestrictionTag.DATA_EGRESS, RestrictionTag.CLOSED_WEIGHTS}),
        notes="US-origin hosted API; closed weights.",
    ),
    "gemini": ModelProvenance(
        origin="us",
        vendor="Google",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({RestrictionTag.DATA_EGRESS, RestrictionTag.CLOSED_WEIGHTS}),
        notes="US-origin hosted API; closed weights.",
    ),
    "xai": ModelProvenance(
        origin="us",
        vendor="xAI",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({RestrictionTag.DATA_EGRESS, RestrictionTag.CLOSED_WEIGHTS}),
        notes="US-origin hosted API (SpaceXAI / xAI); closed weights.",
    ),
    "meta": ModelProvenance(
        origin="us",
        vendor="Meta",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({RestrictionTag.DATA_EGRESS, RestrictionTag.CLOSED_WEIGHTS}),
        notes="US-origin hosted API (Meta Model API / Muse Spark); closed weights.",
    ),
    "moonshot": ModelProvenance(
        origin="cn",
        vendor="Moonshot AI",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({
            RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
            RestrictionTag.NON_US_ORIGIN,
            RestrictionTag.DATA_EGRESS,
            RestrictionTag.CLOSED_WEIGHTS,
        }),
        notes="Chinese-origin hosted API (Moonshot AI, Beijing).",
    ),
    "deepseek": ModelProvenance(
        origin="cn",
        vendor="DeepSeek",
        open_weights=False,
        license="Proprietary",
        hosting=ModelHosting.HOSTED_API,
        restrictions=frozenset({
            RestrictionTag.FOREIGN_ADVERSARY_ORIGIN,
            RestrictionTag.NON_US_ORIGIN,
            RestrictionTag.DATA_EGRESS,
            RestrictionTag.CLOSED_WEIGHTS,
        }),
        notes="Chinese-origin hosted API (DeepSeek).",
    ),
}


def _apply_default_provenance(registry: Dict[str, Dict[str, "ModelSpec"]]) -> None:
    """Fill provider-default provenance for any spec that lacks its own (ADR-0116).

    Explicit per-model provenance is preserved; only specs
    with ``provenance is None`` whose provider has a default are updated. Specs are
    frozen, so we rebuild them via ``model_copy``.
    """
    for provider, models in registry.items():
        default = _PROVIDER_DEFAULT_PROVENANCE.get(provider)
        if default is None:
            continue
        for name, spec in list(models.items()):
            if spec.provenance is None:
                models[name] = spec.model_copy(update={"provenance": default})


# Best-effort public launch dates keyed by (provider, registry_key).
# Prefer setting ``released_at=`` on new ModelSpec constructors; this map backfills
# existing entries and is skipped when the constructor already set a date.
# Sources: provider announcements / docs comments in this file; day precision when known,
# otherwise first-of-month approximations.
_MODEL_RELEASED_AT: Dict[Tuple[str, str], date] = {
    # mock
    ("mock", "mock-small"): date(2024, 1, 1),
    ("mock", "mock-script"): date(2026, 12, 7),
    # openai — chat
    ("openai", "gpt-4o"): date(2024, 5, 13),
    ("openai", "gpt-4o-mini"): date(2024, 7, 18),
    ("openai", "gpt-4.1"): date(2025, 4, 14),
    ("openai", "gpt-4.1-mini"): date(2025, 4, 14),
    ("openai", "gpt-5.1"): date(2025, 11, 13),
    ("openai", "gpt-5.2"): date(2025, 12, 11),
    ("openai", "gpt-5.4"): date(2026, 3, 5),
    ("openai", "gpt-5.4-mini"): date(2026, 3, 5),
    ("openai", "gpt-5.4-nano"): date(2026, 3, 5),
    ("openai", "gpt-5.5"): date(2026, 4, 23),
    # openai — image
    ("openai", "gpt-image-2"): date(2026, 4, 21),
    # anthropic — dates from GET /v1/models `released_at` (2026-07-23)
    ("anthropic", "claude-haiku-4-5-20251001"): date(2025, 10, 15),
    ("anthropic", "claude-opus-4-5-20251101"): date(2025, 11, 24),
    ("anthropic", "claude-sonnet-4-6"): date(2026, 2, 17),
    ("anthropic", "claude-sonnet-4.6"): date(2026, 2, 17),
    ("anthropic", "claude-opus-4-6"): date(2026, 2, 4),
    ("anthropic", "claude-opus-4-7"): date(2026, 4, 14),
    ("anthropic", "claude-opus-4.7"): date(2026, 4, 14),
    # moonshot — live catalog only (k2.5 / older k2 retired 2026)
    ("moonshot", "kimi-k2.6"): date(2026, 5, 1),
    ("moonshot", "kimi-k2.7-code"): date(2026, 6, 1),
    ("moonshot", "kimi-k2.7-code-highspeed"): date(2026, 6, 1),
    ("moonshot", "kimi-k3"): date(2026, 7, 1),
    ("moonshot", "kimi-k3.1-pro"): date(2026, 10, 23),
    ("moonshot", "kimi-k3.1-pro-highspeed"): date(2026, 10, 23),
    # xai
    ("xai", "grok-4.5"): date(2026, 6, 1),
    ("xai", "grok-4.6"): date(2026, 8, 12),
    ("xai", "grok-4.7"): date(2026, 9, 1),
    # meta — Muse Spark 1.2 announced 2026-08-05; 1.1 is the earlier checkpoint
    ("meta", "muse-spark-1.1"): date(2026, 7, 1),
    ("meta", "muse-spark-1.2"): date(2026, 8, 5),
    ("meta", "muse-spark-1.3"): date(2026, 9, 2),
    # deepseek — V4.1-Flash shipped 2026-09-10; floating deepseek-flash tracks current
    ("deepseek", "deepseek-v4.1-flash"): date(2026, 9, 10),
    ("deepseek", "deepseek-flash"): date(2026, 9, 10),
    ("deepseek", "deepseek-v4-flash"): date(2026, 9, 10),
    ("deepseek", "deepseek-v4-pro"): date(2026, 7, 1),
    # gemini
    ("gemini", "gemini-2.5-flash-lite"): date(2025, 7, 22),
    ("gemini", "gemini-3-flash-preview"): date(2025, 12, 1),
    ("gemini", "gemini-3.1-pro-preview"): date(2026, 2, 1),
    ("gemini", "gemini-3.1-flash-lite"): date(2026, 5, 7),
    ("gemini", "gemini-3.5-flash-lite"): date(2026, 7, 21),
    ("gemini", "gemini-3.6-flash"): date(2026, 7, 21),
    ("gemini", "gemini-3.8-flash"): date(2026, 9, 2),
    ("gemini", "gemini-4-carbon"): date(2026, 11, 10),
    ("gemini", "gemini-4-hydrogen"): date(2026, 11, 12),
    ("gemini", "gemini-4-neon"): date(2026, 11, 18),
    ("gemini", "gemini-helium"): date(2026, 12, 18),
}


def _apply_released_at(registry: Dict[str, Dict[str, "ModelSpec"]]) -> None:
    """Fill ``released_at`` from ``_MODEL_RELEASED_AT`` when the spec left it unset."""
    for (provider, key), released in _MODEL_RELEASED_AT.items():
        models = registry.get(provider)
        if not models or key not in models:
            continue
        spec = models[key]
        if spec.released_at is None:
            models[key] = spec.model_copy(update={"released_at": released})


# ADR-0124: hosted chat/completions providers that participate in prompt caching.
# Image-only specs (CAP_IMAGE_GENERATION without CAP_STREAM) are skipped.
_PROMPT_CACHING_PROVIDERS = frozenset({"openai", "anthropic", "xai", "moonshot", "deepseek", "meta"})


def _apply_prompt_caching_capability(registry: Dict[str, Dict[str, "ModelSpec"]]) -> None:
    """Tag eligible hosted text models with CAP_PROMPT_CACHING (ADR-0124).

    Explicit per-model capabilities that already include the cap are preserved.
    Image-generation-only and non-eligible providers are left unchanged.
    """
    for provider, models in registry.items():
        if provider not in _PROMPT_CACHING_PROVIDERS:
            continue
        for name, spec in list(models.items()):
            caps = set(spec.capabilities or set())
            if CAP_PROMPT_CACHING in caps:
                continue
            # Skip image-only models (no streaming chat path).
            if CAP_IMAGE_GENERATION in caps and CAP_STREAM not in caps:
                continue
            if CAP_STREAM not in caps:
                continue
            caps.add(CAP_PROMPT_CACHING)
            models[name] = spec.model_copy(update={"capabilities": caps})


_apply_default_provenance(MODEL_REGISTRY)
_apply_released_at(MODEL_REGISTRY)
_apply_prompt_caching_capability(MODEL_REGISTRY)


__all__ = [
    "ModelSpec",
    "ModelProvenance",
    "ModelHosting",
    "RestrictionTag",
    "MODEL_REGISTRY",
    "CAP_STREAM",
    "CAP_VISION",
    "CAP_TOOL_USE",
    "CAP_JSON_MODE",
    "CAP_SYSTEM_PROMPT",
    "CAP_REASONING",
    "CAP_IMAGE_GENERATION",
    "CAP_STRUCTURED_OUTPUT",
    "CAP_PROMPT_CACHING",
]

