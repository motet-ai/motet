"""
Motet - Configuration Management

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-14

Description:
    Configuration management system for the Motet distributed framework.
    Provides centralized configuration with environment variable support.

Dependencies:
    - pydantic-settings: Settings management with validation
    - pydantic: Field metadata and validators
    - typing: Type hints and annotations
    - Environment variable loading

Usage:
    from motet.core.config import get_config, own_config

    # Read a setting: the process's shared settings
    model_name = get_config().model_name

    # Change settings for one request or one owner: a private copy
    config = own_config()
    config.tenant_id = "acme"

Notes:
    - Every setting reads its MOTET_-prefixed environment name only; provider
      keys are MOTET_<PROVIDER>_API_KEY (MOTET_OPENAI_API_KEY, …), so a host's
      OPENAI_API_KEY or GEMINI_API_KEY is never picked up
    - Includes validation and type checking
    - Provides default values and overrides
    - Integrates with distributed architecture
    - Building ``Config()`` reads the environment and the ``.env`` file and
      validates every field: milliseconds. Code that reads a setting calls
      ``get_config()``, which builds the settings once and again only when
      the settings class, the working directory or a ``MOTET_`` environment
      variable changes (a check of microseconds), so a test that sets a
      variable sees it at its next read.
    - The shared settings are read-only: assigning to them raises. Code
      that changes settings (a request stamping its principal, a seat
      applying what its wake carries, whatever a stack is built on) takes
      ``own_config()``, a private copy, or builds ``Config()`` itself.
    - A seat's snapshot needs no reset: the shared settings are a function
      of the process's environment, which a restore does not change.
"""

from __future__ import annotations

import os
from typing import Any, Literal, Optional, Tuple

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .constants import DEFAULT_REDIS_URL, DEFAULT_RATE_LIMIT_PER_MINUTE, REDIS_MAX_CONNECTIONS
from .types import DEFAULT_MODEL_NAME, DEFAULT_MODEL_PROVIDER, ReasoningEffort


class Config(BaseSettings):
    # Model — the stack default (types.DEFAULT_MODEL_*: Claude Haiku 5.5); any provider via override.
    model_provider: str = DEFAULT_MODEL_PROVIDER  # mock|openai|anthropic|gemini|moonshot|deepseek|xai|local
    model_name: str = DEFAULT_MODEL_NAME
    openai_model_name: str = "gpt-4o-mini"
    anthropic_model_name: str = "claude-haiku-5-5"
    gemini_model_name: str = "gemini-2.5-flash"

    @model_validator(mode="after")
    def _align_mock_model_name(self) -> "Config":
        """
        When provider is mock but model_name is still an OpenAI leftover default
        (common when only MOTET_MODEL_PROVIDER=mock is set), use mock-small.
        """
        if self.model_provider != "mock":
            return self
        name = (self.model_name or "").strip()
        if not name or name.startswith("gpt-") or name.startswith("o1") or name.startswith("o3"):
            self.model_name = "mock-small"
        return self
    # ADR-0113: default image-generation model. Used when an image_generation request
    # does not specify a provider/model, since the text default model cannot generate images.
    image_model_provider: str = "openai"
    image_model_name: str = "gpt-image-2.6-sunburst"
    # The quality an image request gets when it names none. Left to the model,
    # gpt-image-2.6 draws at a rung that costs about twice medium.
    image_default_quality: str = "medium"
    # ADR-0064: Extended thinking (reasoning) for o-series/gpt-5/Kimi; UI can set via chat overrides
    enable_thinking: bool = False
    reasoning_effort: ReasoningEffort = "medium"
    # A conversation's history in tokens before the model's and the turn's limits (core.prepare_context);
    # an agent's history_tokens takes its place.
    history_tokens: int = 100000
    # Per-turn spend rails for the agent loop. Iteration count alone lets a
    # tool-heavy turn burn hundreds of thousands of prompt tokens before it
    # stops. 0 disables the matching rail. The prompt-token rail counts
    # prompt tokens not read from the provider's cache.
    agent_max_cost_usd: float = 2.50
    agent_max_prompt_tokens: int = 500000

    # Memory
    enable_memory: bool = True
    memory_backend: str = "inmemory"  # inmemory|redis
    redis_url: str = DEFAULT_REDIS_URL
    redis_max_connections: int = REDIS_MAX_CONNECTIONS
    memory_ttl_seconds: Optional[int] = None
    # Memory semantics
    memory_short_term_tag: str = "stm"
    memory_agent_scope_mode: Literal["disabled", "prefer", "strict"] = "prefer"
    memory_agent_tag_prefix: str = "agent:"
    # core.memory_store and core.memory_recall in every agentic turn's tools
    # (MOTET_MEMORY_TOOLS_STARTING), not only on memory intent. Off until the
    # memory evaluation shows it adds no steps to other turns.
    memory_tools_starting: bool = False
    enable_vector_memory: bool = False
    embedding_model: str = "google/embeddinggemma-2"
    embedding_topology: Literal["in_process", "sibling"] = "sibling"  # in_process only by this setting
    embedding_endpoint: Optional[str] = None
    embedding_request_timeout_seconds: float = 10.0
    # Texts per batch request and the timeout of one batch request; the embedding client's defaults
    # (DEFAULT_MAX_BATCH_SIZE, DEFAULT_BATCH_TIMEOUT_SECONDS) say why.
    embedding_request_max_batch: int = 8
    embedding_batch_timeout_seconds: float = 60.0
    embedding_request_max_attempts: int = 3
    embedding_retry_backoff_seconds: float = 0.25
    embedding_circuit_breaker_failure_threshold: int = 3
    embedding_circuit_breaker_recovery_timeout_seconds: float = 30.0
    artifact_rag_enabled: bool = True
    artifact_rag_index_on_derivation: bool = True
    artifact_rag_top_k: int = 5
    artifact_rag_similarity_threshold: float = 0.0
    artifact_rag_hybrid_enabled: bool = True
    artifact_rag_vector_weight: float = 0.5
    artifact_rag_lexical_weight: float = 0.5
    artifact_rag_candidate_multiplier: int = 10
    artifact_rag_chunk_size: int = 2000
    artifact_rag_chunk_overlap: int = 300
    artifact_rag_token_budget: int = 4000
    # A document attached to a message goes in whole up to this many tokens, and every attachment in the
    # conversation shares the second budget (newest first); past either, the document's outline.
    artifact_rag_inline_tokens: int = 16000
    artifact_rag_conversation_tokens: int = 48000
    # Command audit record: workers append events to {tid}:audit:events
    # (motet.core.audit.events reads these two from the environment on each
    # dispatch); the platform ingest consumer writes Postgres at
    # audit_database_url. Seats and tenant workers never hold that URL.
    audit_enabled: bool = True
    audit_stream_maxlen: int = 50000
    audit_database_url: Optional[str] = None
    # Valkey Search LTM vectors (ADR-0092); index name/prefix also via MOTET_MEMORY_VECTOR_VALKEY_*
    memory_vector_valkey_index: Optional[str] = None
    memory_vector_valkey_prefix: Optional[str] = None
    memory_vector_redis_client_id: str = "memory_vector_valkey"

    # Retrieval/caching
    enable_embedding_cache: bool = True
    enable_result_cache: bool = False

    # Function discovery (ADR-0075 hard cutover)
    # Shared, canonical discovery index settings. All workers should point at the
    # same persistent location and coordinate writes via a distributed lock.
    function_discovery_persist_dir: Optional[str] = None
    function_discovery_writer_lock_ttl_seconds: int = 120
    function_discovery_manifest_file: str = "function_discovery_manifest.json"
    # The manifest lives in Redis alongside the index it describes; the on-disk
    # copy under persist_dir is only a local cache. Workers do not share a
    # filesystem, so a file-only manifest made every worker believe no index
    # existed and rebuild the shared one from its own catalog (#156).
    function_discovery_manifest_redis_key: str = "motet:function_discovery:manifest"
    # How long a tenant seat waits for the platform to publish its tenant
    # index copy before it materializes the copy itself.
    function_discovery_tenant_wait_seconds: int = 15

    # Agent Skills (ADR-0073 / agentskills.io progressive disclosure).
    # Filesystem discovery scans server-side .agents/skills roots; the local
    # stack turns it on, hosted stacks and seats take skills as bundles only.
    enable_filesystem_skills: bool = False
    project_root: Optional[str] = None  # project .agents/skills root; the working directory when unset
    skill_paths: Optional[str] = None  # comma or os.pathsep separated .agents/skills roots or skill dirs
    # The most skills a discovery-mode agent (no skill_ids allowlist) lists in its
    # prompt catalog; past it the catalog is one line pointing at core.tools_search,
    # and core.activate_skill's name is no longer an enum. 40 is where the
    # catalog still held for both models the skill catalog run tried
    # (tests/evaluation/tools_search/README.md); at 80 gpt-4o-mini began false activations.
    skill_catalog_max_listed: int = 40

    # Logging
    log_level: str = "INFO"

    # OpenTelemetry
    otel_enabled: bool = False
    otel_exporter: str = "otlp"  # otlp|memory
    otel_otlp_endpoint: Optional[str] = None

    # Provider API keys read MOTET_<PROVIDER>_API_KEY only. A host's vendor
    # variable (OPENAI_API_KEY, …) never becomes the platform key.
    openai_api_key: Optional[str] = None
    anthropic_api_key: Optional[str] = None
    moonshot_api_key: Optional[str] = None
    xai_api_key: Optional[str] = None
    deepseek_api_key: Optional[str] = None
    meta_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None

    # ============================================================================================
    # Provider policy and model profiles (ADR-0064)
    # ============================================================================================
    # Provider-native built-in tools policy (ADR-0064)
    # When enabled, the system may expose provider built-ins (e.g., OpenAI web search) as virtual tools
    # subject to capability gating and allowlisting.
    enable_tools: bool = False

    # Model profiles (ADR-0064)
    # When enabled, model routing + policy can be overridden per-tenant/per-model from Redis.
    enable_model_profiles: bool = False
    model_profile_name: str = "default"

    # Scheduled command model profile (ADR-0064)
    # When set, scheduled commands can default to a different ModelProfile than interactive turns.
    # This is a policy/routing hint only (adapter + built-in tool policy + default model_settings), not a provider/model selector.
    scheduled_model_profile_name: str = "scheduled-default"

    # Model profile seeding (ADR-0064)
    # Optional: seed model profiles into Redis from a YAML/JSON config file on startup.
    # This is intended for Docker/local/dev and infrastructure-as-code style deployments.
    seed_model_profiles_on_startup: bool = False
    model_profile_seed_file: Optional[str] = None  # e.g. /app/config/model_profiles.yaml (comma-separated for several)
    model_profile_seed_overwrite: bool = False  # if false, only seeds missing profiles

    # Tool schema strictness (ADR-0137): reject provider tool dicts; require CanonicalToolSchema.
    strict_canonical_tools: bool = True

    # API server
    api_key: Optional[str] = None
    jwt_public_key_pem: Optional[str] = None
    jwt_jwks_url: Optional[str] = None
    jwt_jwks_cache_ttl_seconds: int = 300
    # JWT signature algorithms accepted from the identity provider. RS256 only: an HS256 token signed with
    # the public key as its secret must never verify (algorithm confusion).
    jwt_alg_allowlist: str = "RS256"
    jwt_leeway_seconds: int = 0
    jwt_issuer: Optional[str] = None
    jwt_audience: Optional[str] = None
    keycloak_client_id: Optional[str] = None  # OAuth client ID for Keycloak
    keycloak_public_url: Optional[str] = None  # Public Keycloak URL for browser redirects (e.g., http://localhost:8080)
    # The stack's own address (scheme and host, e.g. https://motet.example.com): where an accepted invitation
    # lands and what the platform's mail to people links to (MOTET_KEYCLOAK_APP_URL).
    keycloak_app_url: Optional[str] = None
    # The service account the API changes an organization's people with (MOTET_KEYCLOAK_PEOPLE_CLIENT_ID /
    # _SECRET). Without a secret the People API reads only; role changes answer 503 people_not_configured.
    # MOTET_KEYCLOAK_LANDING_CLIENT_ID: the Keycloak client an accepted invitation lands on (its home URL is
    # the application). A realm without it lands people on Keycloak's account page.
    keycloak_landing_client_id: str = "motet-welcome"
    keycloak_people_client_id: str = "motet-people"
    keycloak_people_client_secret: Optional[str] = None
    # The service account the platform workers' people sweep signs in with (MOTET_KEYCLOAK_PLATFORM_CLIENT_ID /
    # _SECRET); it may manage users, so only the platform workers are given it. Without a secret the sweep skips.
    keycloak_platform_client_id: str = "motet-platform"
    keycloak_platform_client_secret: Optional[str] = None
    # MOTET_PEOPLE_SWEEP_DROP_REMOVED: the sweep also ends the membership of people an admin removed. Off: they
    # stay members, marked removed, so a restore is one call.
    people_sweep_drop_removed: bool = False
    # User grants (MOTET_USER_GRANT_MODE): off | log | enforce. Off mints nothing;
    # log mints and carries grants and logs failed checks; enforce refuses them.
    user_grant_mode: str = "enforce"
    
    # Identity mapping
    jwt_sub_claim: str = "sub"
    jwt_roles_claim: str = "roles"
    jwt_tenant_claims: str = "tid,org,tenant,tenant_id,org_id,organization"
    jwt_organization_claim: str = "organization"
    jwt_project_claims: str = "project_id,project"  # project identifier claim keys
    deployment_environment: str = "development"  # local|development|test|staging|production
    allow_insecure_principal_headers: bool = False
    # Proxies whose X-Forwarded-For the limiters believe: loopback and the private ranges, where nginx
    # (on the host or in the compose network) is. A direct caller's X-Forwarded-For is ignored.
    trusted_proxy_cidrs: str = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
    allow_insecure_principal_headers_in_non_dev: bool = False
    tenant_id_map_json: Optional[str] = None
    # Multi-tenancy behavior
    principal_id: Optional[str] = None
    tenant_id: Optional[str] = None
    project_id: Optional[str] = None  # the project a request runs in when it names none (default: "default")
    tenant_enforce_memory_filter: bool = False
    tenant_enforce_trace_filter: bool = False
    require_auth_for_ops_endpoints: bool = False  # gate /metrics behind auth
    cors_allowed_origins: str = ""  # comma-separated origins; empty = same-origin only
    cors_allow_credentials: bool = False
    cors_allowed_methods: str = "GET,POST,PUT,DELETE,OPTIONS,PATCH"
    cors_allowed_headers: str = "Authorization,Content-Type,X-Request-ID,X-Tenant-ID,X-Principal-ID,X-Motet-Organization"
    rate_limit_per_minute: int = DEFAULT_RATE_LIMIT_PER_MINUTE
    rate_limit_window_seconds: int = 60
    rate_limit_backend: str = "memory"  # memory|redis
    auth_failure_limit_per_minute: Optional[int] = 10
    auth_failure_window_seconds: int = 60
    security_headers_enabled: bool = True
    security_headers_csp: str = (
        "default-src 'self'; "
        "base-uri 'self'; "
        "frame-ancestors 'none'; "
        "form-action 'self'; "
        "object-src 'none'; "
        "img-src 'self' data: blob: https:; "
        "font-src 'self' data: https:; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https:; "
        "style-src 'self' 'unsafe-inline' https:; "
        "connect-src 'self' https: http: ws: wss:"
    )
    security_headers_hsts_max_age_seconds: int = 31536000
    security_headers_hsts_include_subdomains: bool = True
    security_headers_hsts_preload: bool = False

    # OpenAI-compatible API facade (ADR-0125)
    # Inbound OpenAI wire (/v1/chat/completions, /v1/models, /v1/responses) for
    # drop-in clients. Disabled by default: enabling it exposes Motet models
    # (and, in hosted_tools/agent modes, tools) to third-party clients.
    openai_compat_enabled: bool = False
    openai_compat_prefix: str = "/v1"
    # Fallback facade mode when a service account carries no explicit policy.
    openai_compat_default_mode: str = "passthrough"  # passthrough|hosted_tools|agent
    # Comma-separated "provider/model" ids allowed when a service account carries
    # no explicit allowlist. Empty means deny-all (ADR-0125 §11a deny-by-default).
    openai_compat_default_allowed_models: str = ""
    # Allow mode selection via request header/body extension. Service-account
    # binding and model aliases take precedence regardless (ADR-0125 §5c).
    openai_compat_allow_request_mode_override: bool = False
    # Comma-separated canonical tool names the facade may execute server-side in
    # hosted_tools mode. Supports "prefix.*" wildcards. Empty means no Motet tool
    # is exposed, so enabling the mode alone grants nothing (ADR-0125 §11b).
    openai_compat_hosted_tools_allowlist: str = ""
    openai_compat_max_tool_iterations: int = 8
    openai_compat_stream_keepalive_seconds: int = 15
    openai_compat_session_ttl_seconds: int = 604800  # response_id -> conversation mapping
    # ADR-0125 §5c.1: in agent mode, honor client-declared tools as handback tools —
    # the agent stack suspends (ADR-0127) and returns OpenAI tool_calls when the model
    # picks one; a follow-up request with the role=tool results resumes the turn.
    # False restores the Motet-owned-loop-only agent mode (client tools ignored).
    openai_compat_agent_client_tools: bool = True
    # Default agent id when facade mode is agent and the request omits
    # motet_agent_id, and the service account carries no agent_id. Empty →
    # MotetStack / agent_turn resolve to core.default. Prefer binding agent_id
    # on the SA for Cursor BYOK; this env is the process-wide fallback.
    openai_compat_default_agent_id: str = ""
    # ADR-0125 §5d: infer conversation continuity for stateless clients (agent mode).
    # Chat Completions clients such as Cursor resend the full transcript each turn
    # with no session header; fingerprinting the transcript prefix rejoins those
    # turns to the same Motet conversation so memory and prompt caching survive.
    openai_compat_infer_session: bool = True
    # ADR-0125 §5d: append a visible session banner carrying the conversation id to
    # agent-mode replies, so a stateless client echoes an explicit reference back
    # instead of relying on the fingerprint alone. Two chat windows whose opening
    # exchange is byte-identical fingerprint the same but banner differently, so
    # this is what keeps them from merging. off | first | every; "every" also
    # survives client-side history compaction that drops the opening messages.
    # Banners are stripped from inbound history, so the model never sees them.
    openai_compat_session_banner: str = "every"
    # Ask the model to preserve the banner when it rewrites a transcript. Cursor
    # BYOK routes its own history summarization back through this endpoint, so a
    # system-prompt line is the only lever the facade has over that rewrite.
    openai_compat_session_banner_guard: bool = True
    # When true (and the SA does not set force_thinking), enable Motet thinking for
    # CAP_REASONING models even if the client omits reasoning opt-in. Useful for
    # Cursor BYOK, which often sends plain Chat Completions with no reasoning fields.
    openai_compat_force_thinking: bool = False
    openai_compat_force_thinking_effort: str = "medium"

    # Tools
    file_read_allowlist: Optional[str] = None  # comma-separated absolute dirs
    file_read_max_bytes: int = 65536
    http_tool_allow_domains: Optional[str] = None  # comma-separated hostnames
    http_tool_deny_domains: Optional[str] = None  # comma-separated hostnames
    # true lets the HTTP tools fetch private, loopback and link-local addresses (a stack whose agents fetch
    # its own services); otherwise every address a fetched host resolves to must be public.
    http_tool_allow_private: bool = False
    # MCP integration (client/server) – optional, behind flags
    mcp_enabled: bool = False
    # Remote MCP servers a tenant adds (motet.core.mcp.remote_bridge): operator
    # host lists (comma-separated; an empty allow list allows any public host),
    # and private and http URLs, for a local stack's own servers only.
    mcp_remote_allow_domains: Optional[str] = None
    mcp_remote_deny_domains: Optional[str] = None
    mcp_remote_allow_private: bool = False
    # A git deploy a tenant's admin asks for (motet.core.bundles.bundle_git): http and
    # private addresses for the repository URL, for a local stack's own git servers only.
    deploy_git_allow_private: bool = False
    # The Pythons publish may install into a skills bundle's exec image for a
    # script whose PEP 723 requires-python excludes the stack's own (comma-separated
    # minor versions; the newest one a block admits is used).
    skill_script_pythons: str = "3.12,3.13,3.14"
    # A tenant's stdio MCP servers from an image (motet.core.mcp.tenant_servers): the
    # registries an image source may name (comma-separated hosts; unset is docker.io,
    # ghcr.io, quay.io and public.ecr.aws; the stack's build registry always), and the
    # largest image a publish copies, in bytes (2 GiB).
    mcp_image_registries: Optional[str] = None
    mcp_image_max_bytes: int = 2 * 1024 * 1024 * 1024

    # ADR-0105 (LocalInferenceManager hoist): the local inference manager is a sibling
    # deployment. It runs as an independent supervised
    # service (the ``local-inference`` compose service in dev, a sibling Deployment in
    # cloud k8s) rather than a per-worker subprocess, so it survives worker restarts while
    # keeping models warm.
    #
    #   - MOTET_LOCAL_INFERENCE_MANAGER_ID : the bus-routing prefix shared between every
    #                                        LocalInferenceClient (in the worker) and the sibling
    #                                        LocalInferenceManager. All request/response Redis
    #                                        Streams are keyed ``local-inference:{manager_id}:...``
    #                                        so one manager serves N workers and no two managers
    #                                        sharing a Redis bus claim each other's traffic
    #                                        (ADR-0105 §R2/§R3). The client/manager read this env
    #                                        var directly; this field documents the contract and
    #                                        gives a typed accessor. Defaults to the same value the
    #                                        client/manager fall back to when unset.
    local_inference_manager_id: str = "local-inference-default"

    # Tool policies
    tool_allowlist: Optional[str] = None  # comma-separated tool names
    tool_denylist: Optional[str] = None  # comma-separated tool names
    tool_role_policies_json: Optional[str] = None  # JSON mapping role -> [tools]
    # Inline memory cap for ToolInvocation.arguments_json; oversized args are
    # offloaded to ArtifactKind.TOOL_ARGUMENTS (arguments_artifact_id) for replay.
    tool_invocation_arguments_max_bytes: int = 8192

    # Canonical transcript storage/replay (impl-070; ADR-0061/ADR-0064) is always on:
    # finalize_turn persists a TranscriptItem list per turn; prepare_context/conversation_get
    # retrieve history from conversation_transcript memories.
    # Tool artifact storage (raw payloads) - policy-gated
    store_tool_artifacts: bool = True  # Off by default for sensitive tools
    # Tools whose every result is stored (comma-separated canonical names). Empty: none, so a result is
    # stored only when it is large (tool_result_artifact_min_bytes). "*": every tool the deny rules allow.
    tool_artifact_allowlist: Optional[str] = ""
    tool_artifact_denylist: Optional[str] = None  # comma-separated tool names (OAuth, auth, downloads, binary)
    # When result JSON exceeds this size, store TOOL_ARTIFACT even if the tool is
    # not on the allowlist (still respects denylist + sensitive-name deny). Keeps
    # full payloads out of LLM history while preserving them for artifact_read.
    tool_result_artifact_min_bytes: int = 8192
    # A tool result whose JSON is longer than this many characters crosses the command queue as a view:
    # the head and tail of its text and the id of the artifact that holds all of it.
    tool_result_inline_max_chars: int = 262144
    # The most bytes core.http_get reads of one response body; it stops there and says so.
    http_get_max_bytes: int = 5000000
    artifact_store_backend: str = "redis"  # redis|s3|postgres (future)
    artifact_store_max_bytes: int = 25_000_000  # 25MB Redis limit
    artifact_max_video_bytes: int = 536_870_912  # 512MB upload cap for video/* (ADR-0118)
    # ADR-0118 Phase A.2: short-lived HMAC tokens that let <video src> hit the
    # stream endpoint without auth headers. Secret must be set explicitly for
    # multi-process API deployments (ephemeral per-process fallback otherwise).
    artifact_playback_token_secret: Optional[str] = None
    artifact_playback_token_ttl_seconds: int = 300
    video_transcription_enabled: bool = True
    video_transcription_backend: str = "none"  # none|whisper_cli|openai_api (worker config, ADR-0119)
    video_transcription_model: str = "base"  # whisper_cli model name or hosted model id (ADR-0119)
    video_transcription_language: str = ""  # ISO language hint; empty = auto-detect (ADR-0118)
    video_transcription_api_base: str = "https://api.openai.com/v1"  # openai_api backend base URL (ADR-0119)
    video_scene_threshold: float = 0.3  # ffmpeg scene-change threshold for keyframes (ADR-0118)
    artifact_store_encryption: bool = True  # Encryption-at-rest (ADR-0056)
    artifact_store_s3_bucket: Optional[str] = None
    artifact_store_s3_prefix: str = "artifacts"
    # ADR-0118: store video/* payloads as raw range-addressable S3 objects so HTTP
    # Range maps to native ranged GetObject (encryption via S3 SSE instead of the
    # app-layer envelope). Set False to keep the envelope (no efficient seeking).
    artifact_store_s3_raw_video_payloads: bool = True
    artifact_store_s3_sse: str = ""  # ""|AES256|aws:kms — SSE for raw payload objects
    artifact_store_s3_sse_kms_key_id: str = ""  # KMS key for aws:kms SSE
    artifact_store_s3_region: Optional[str] = None
    artifact_store_s3_endpoint_url: Optional[str] = None  # SeaweedFS (local) / AWS S3 / S3-compatible endpoint
    artifact_store_s3_access_key_id: Optional[str] = None
    artifact_store_s3_secret_access_key: Optional[str] = None
    artifact_store_s3_session_token: Optional[str] = None
    artifact_store_s3_force_path_style: bool = False
    artifact_store_s3_use_ssl: bool = True
    # Where the S3 transport gets credentials: "default" is the static keys
    # above, else boto3's chain (profile, instance role); "seat_lease" asks
    # the API's seat-credentials endpoint with the seat's vault lease (a
    # Firecracker seat's wake sets it when the platform names a seat role).
    artifact_store_s3_credential_source: Literal["default", "seat_lease"] = "default"
    # The IAM role the API assumes for a seat's tenant-scoped artifact
    # credentials. Unset: seats use the artifact store settings in their own
    # environment, and the seat-credentials endpoint answers 404.
    seat_artifact_role_arn: Optional[str] = None
    # Lifetime of those credentials (900..3600 s; a role chained from an
    # instance role is capped at one hour).
    seat_artifact_credential_seconds: int = Field(default=3600, ge=900, le=3600)
    # The platform's boot-signing key in AWS KMS (an alias or ARN), and the
    # identity that may only sign with it. A bundle disk the platform
    # publishes to the runtime bucket is signed with it; hosts boot nothing
    # from the bucket without a valid signature. The deployer gives these to
    # the platform workers only.
    boot_signing_key_id: Optional[str] = None
    boot_signing_region: Optional[str] = None
    boot_signing_aws_access_key_id: Optional[str] = None
    boot_signing_aws_secret_access_key: Optional[str] = None

    # Conversation analysis. The skip/lightweight/full router is always local;
    # these two are an opt-in cheap pin for the LLM dimensions. Unset (None)
    # means inherit the turn's provider/model — do not default analysis_model
    # to gpt-4o-mini, or every turn silently splits vendors.
    analysis_model: Optional[str] = None
    analysis_provider: Optional[str] = None
    turn_gate_skip_simple: bool = Field(
        default=True,
        description="When true, greetings and acknowledgements skip the tool loop.",
    )

    bundle_thread_pool: int = 0  # 0 = match advertised worker concurrency (--max-async-tasks)
    loop_watchdog_threshold_ms: int = 400
    # A diagnostic for a measured run, off otherwise: record every wait the blocking Valkey client makes on the
    # worker's loop, by the line of Motet's code that made it (``workers.loop_blocking``, ``loop_blocking_valkey``).
    loop_blocking_trace: bool = False

    memory_collections_enabled: bool = False

    # Provider SDK clients (AsyncOpenAI, AsyncAnthropic): a request waits this long for the
    # provider and the SDK retries a retryable failure this many times. The SDK defaults
    # (600 s, 2 retries) outlast model_stream's own timeout, so they are set here.
    model_request_timeout_seconds: float = 120.0
    model_sdk_max_retries: int = 2

    # Circuit breaker settings
    breaker_tool_failure_threshold: int = 5
    breaker_tool_reset_timeout_seconds: float = 30.0
    breaker_model_failure_threshold: int = 5
    breaker_model_reset_timeout_seconds: float = 60.0

    # Redis command serialization settings
    redis_command_size_threshold_bytes: int = 0  # command data stored apart from its message: 0 = always, >0 = past this size
    redis_command_complex_object_threshold: int = 5000  # command data with objects past this many characters is stored apart

    # Events
    events_enabled: bool = True

    # Hosting / deployment
    domain_base: Optional[str] = None  # Base domain (e.g., ai.motet.dev) for URLs/cookies

    # Pydantic v2 settings configuration
    # extra="ignore" so env vars not on this model (e.g. github_token, MCP) do not break Config()
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="MOTET_",
        validate_assignment=True,
        extra="ignore",
        populate_by_name=True,
    )

    def __setattr__(self, name: str, value: Any) -> None:
        held = _shared
        if held is not None and held[2] is self:
            raise AttributeError(
                f"the shared settings are read-only (assigning {name!r}): take own_config() for a copy to change"
            )
        super().__setattr__(name, value)


ENV_PREFIX = "MOTET_"

# (the settings class, what it was built from, the instance): the process's shared settings.
_shared: Optional[Tuple[Any, Any, Any]] = None


def _settings_source() -> Tuple[Any, ...]:
    """What a build of the settings reads: the working directory (its ``.env``) and the ``MOTET_`` variables."""
    raw = getattr(os.environ, "_data", None)
    if isinstance(raw, dict):
        # The mapping behind os.environ, undecoded: a tenth of the cost of decoding every variable.
        prefix: Any = ENV_PREFIX.encode() if raw and isinstance(next(iter(raw)), bytes) else ENV_PREFIX
        variables = tuple(item for item in raw.items() if item[0].startswith(prefix))
    else:
        variables = tuple(item for item in os.environ.items() if item[0].startswith(ENV_PREFIX))
    return os.getcwd(), variables


def get_config() -> Config:
    """The process's settings, to read.

    Built once, and again only when the settings class, the working
    directory or a ``MOTET_`` environment variable has changed since. The
    result is shared and read-only: assigning to it raises. To change
    settings take ``own_config()``.
    """
    global _shared
    settings_class = Config
    source = _settings_source()
    held = _shared
    if held is not None and held[0] is settings_class and held[1] == source:
        return held[2]  # type: ignore[no-any-return]
    instance = settings_class()
    _shared = (settings_class, source, instance)
    return instance


def own_config() -> Config:
    """A private copy of the process's settings, for code that changes them or keeps them as its own."""
    shared = get_config()
    return shared.model_copy() if isinstance(shared, BaseSettings) else shared


__all__ = ["Config", "ENV_PREFIX", "get_config", "own_config"]


