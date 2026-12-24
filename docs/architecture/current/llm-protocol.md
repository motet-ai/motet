# LLM protocol

Orchestration and renderers speak **canonical types only**. Provider adapters translate to and from each vendor’s wire format. Do not emit OpenAI / Anthropic / Gemini shapes in the core.

## Canonical types

- Request / response: `LLMRequest`, `LLMResponse`, `LLMStreamEvent`
- Messages: `Message` with `TextPart` and `MediaPart` (materialized data; adapters map to provider blocks)
- Tool calls: `tool_calls_canonical` with `ToolCallRequest` / `ToolCallResult`. No ChatCompletions `tool_calls` fields in orchestration
- Streaming events: `text_delta`, `tool_call_delta`, `tool_call_complete`, `tool_use`, `citations`, `stop`, `usage`, `error`
- Provider-native tools surface as canonical `tool_use` with `kind="provider"`

## Where conversion happens

| Direction | Owner |
|---|---|
| Outbound MCP names and replayed tool-call names | `model.py` (`tool_canonical_to_wire`) before `adapter.complete` / `adapter.stream` |
| Known tool names in tool and parameter descriptions, and in authored system prompts (`AUTHORED_PROMPT_KEY` in message metadata) | `model.py` (`tool_names_in_text_to_wire`), same pass; authors write canonical names |
| Hint text inside tool results or user messages a tool sends (data, never rewritten) | `model_tool_name` in `motet/core/tools/name_hints.py`; bundles use `motet_sdk.model_tool_name` |
| Inbound provider tool calls | `inbound_tool_call_request` (`tool_wire_to_canonical`) |
| OpenAI HTTP facade (a **client** wire) | `openai_compat/translation.py` |
| A tool name the model writes as an **argument** (`core.tool_call` `tool_name`, `core.tool_describe` `name`, a `core.tools_search` query, `core.spawn_agents` task `tools`) | `normalize_tool_name` in `motet/core/tools/presentation.py` |

The argument row is not a second convert of a tool-call name: it is model input copied from the tool list, read by the meta tools. `tool_execution` dispatch stays canonical-only. Do **not** add a second outbound convert in `schema_exporter` or adapter formatters. `schema_exporter` stays canonical-only. Adapters render names already converted by `model.py`.

MCP name forms:

- Canonical inside Motet: `mcp.server_id.tool_name`
- Wire at the LLM provider boundary: `mcp__server_id__tool_name`
- Workflows stay `workflow_<id>` — no wire transform

## Routing and policy

- **ModelSpec**: what a model is (capabilities, adapters, fallbacks)
- **ModelProfile**: per-tenant (optional per-project) policy any member reads and only the organization's admin changes (`PUT /api/v1/models/profiles/{name}`) — preferred adapter, tool allowlists, default settings. Redis, or seed from `config/model_profiles.yaml`
- **Availability**: `GET /api/v1/models` marks a model `available` when a call could be served: it has the key it needs. A model endpoint's declared models are always marked available to the organization that may use them; the server is not asked. Chat Explorer lists only available models.
- **Model endpoints** (`motet/core/models/endpoints.py`): a configured server, over `chat_completions` (default) or `responses`, whose name is the provider name. The operator's come from `MOTET_MODEL_ENDPOINTS_FILE` and serve every organization its provider policy allows (a faulty one, or a file that cannot be read, is logged and left out, and the API starts); an organization's are its own vault row (`/api/v1/model-endpoints`), public HTTPS only. A call runs only a declared model over the endpoint's protocol, with the endpoint's sign-in and no other credential. A listed private range (`MOTET_MODEL_ENDPOINT_PRIVATE_RANGES`) is reachable by operator endpoints from worker seats only; a range over Motet's own networks or a metadata address stops the stack from starting. A name with a listed address is dialled at its listed addresses alone; otherwise one refused address refuses the name. Connecting to an address is given up after 10 seconds. The endpoint Responses adapter sends every message item typed and leaves out reasoning rebuilt from a summary. Built-in provider names are never endpoint names, and an operator's name wins over an organization's.

Precedence: request override → ModelProfile → ModelSpec defaults → provider default.

## Provider keys

Every provider call takes its key from `resolve_provider_key` (`motet/core/models/provider_keys.py`): the tenant's own `provider:{provider}` key when it has one, else the platform's when the tenant's provider policy allows it ([auth-oauth.md](./auth-oauth.md), Provider keys). Adapters receive `api_key` / `{provider}_api_key` and, from a tenant key, `base_url`, `organization` and `project`; a tenant `base_url` wins over the ModelSpec's. A 401 or 403 on a tenant's key fails the command with `ProviderKeyRejected`, raised from the adapter's exception or its stream `error` event; it is never retried on another key. Model inference, streaming, image generation and the facade's passthrough (which dispatches those commands) share the one path; video transcription and the models list's readiness (`key_source` per entry) use the same resolver.

## Provider errors

A provider SDK's exception never leaves the provider boundary: it holds the HTTP request and response, which cannot be serialized. `provider_error_from` (`motet/core/models/adapters/provider_errors.py`) turns it into a `ProviderError` whose attributes are plain values: `provider`, `code`, `status_code`, `provider_error_type`, `provider_message` (the provider's own text), `request_id`, `retryable`, `retry_after_seconds`. `str()` reads `Anthropic call failed (provider_billing, HTTP 400 invalid_request_error): <provider's message>`.

| `code` | `retryable` | When |
|---|---|---|
| `provider_billing` | no | No credit or quota: 402, `insufficient_quota`, "credit balance is too low" (Anthropic answers 400), "exceeded your current quota" with no time window |
| `provider_auth` | no | 401, 403 |
| `provider_model_not_found` | no | 404 |
| `provider_prompt_too_long` | no | A 4xx refusing the prompt's length: `context_length_exceeded`, "prompt is too long", "maximum context length", "maximum prompt length", "exceeds the maximum number of tokens", "exceeded model token limit". The agentic loop fits the prompt to the window the refusal names and sends the call once more (`current/agent-turn.md`) |
| `provider_bad_request` | no | Any other 4xx |
| `provider_rate_limited` | yes | 429 (`retry_after_seconds` from `retry-after`, else a Google `RetryInfo` `retryDelay`), and a quota over a time window even in billing words: Gemini's free tier answers 429 `RESOURCE_EXHAUSTED` "exceeded your current quota ... check your plan and billing" for its requests-per-minute and per-day limits, which the message or the `QuotaFailure` quota id names (`PerMinute`, `PerDay`) |
| `provider_overloaded` | yes | 5xx, 529 |
| `provider_timeout` | yes | SDK timeout, 408, 504 |
| `provider_unreachable` | yes | No connection |
| `provider_error` | no | An SDK error with none of the above |

`retryable` is about sending the same request later; the SDKs have already retried 429, 5xx and connection errors by then.

- `model_inference`, `model_stream` and `image_generation` map the adapter's exception (after the tenant-key check above, which still wins on a tenant key's 401/403), log `model_provider_error` with the fields and the model, and fail with the `ProviderError`. The Anthropic adapter's `complete` already raises it.
- A stream's terminal `ErrorEvent` carries the same `code`, `provider`, `status_code`, `retryable` and `request_id` (`provider_error_event`, used by the Anthropic, OpenAI, DeepSeek, Moonshot and Gemini adapters), and `model_stream` raises it as a `ProviderError`.
- The command's error envelope is `type: ProviderError` with the fields in `error.details` and `recoverable` = `retryable`, so `motet.do` callers read `CommandExecutionError.details["code"]`. `model_call_failure` describes any failed model call as `(code, message, retryable)`.
- Independently, a command error envelope's `details` keep only an exception's attributes that are plain JSON data ([commands.md](./commands.md)); an unmapped exception holding objects still serializes.

## Structured output

`OutputContract` is the provider-independent constraint. Agents may declare it on `AgentConfig` / turn data. A model endpoint is sent the schema as `response_format` (Chat Completions) or `text.format` (Responses); whether its server holds the reply to it is what the model's `structured_output` declaration says.

Anthropic: models that reject a forced `tool_choice` (Fable 5.1+, Mythos 5.1+, Opus 5.5+, Sonnet 5.5+) get `output_config.format` with the schema passed through the SDK's `transform_schema`; it works with thinking on. Other Claude models force one schema tool and unwrap its input as the JSON text; that path is skipped when thinking is on. Caller tools degrade both to unconstrained.

## Anthropic request shape

The adapter parses family and version from the model id and builds the request from that, never from a model list:

- **Thinking off** (`enable_thinking` false): think-by-default models get an explicit off shape: `disabled` on Opus 5, Sonnet 5 and Haiku 5+, `between_tools` on Sonnet 5.5+. Effort is clamped to `high` where the off shape rejects more (Opus 5, Sonnet 5.5, Haiku 5.5). Fable, Mythos and Opus 5.5+ have no off shape: `thinking` is omitted and only an explicit `reasoning_effort` is sent.
- **Thinking on**: adaptive models get `{type: adaptive, display}` plus `output_config.effort`; pre-4.6 models get a fixed budget.
- **Default effort** is Anthropic's own: `medium` on Opus 5.5+ and Haiku 5.5+, `high` on other adaptive models.
- **Beta headers**: `interleaved-thinking-2025-05-14` goes only with fixed-budget thinking; adaptive thinking interleaves without it.
- **Usage**: `prompt_tokens` is `input_tokens` plus cache reads and cache writes, so it is the whole prompt as on every other provider. `usage.cache_creation.ephemeral_1h_input_tokens` becomes `cache_creation_1h_tokens`, the 1-hour part of the writes, so it is priced at the 1-hour rate. Cache breakpoints request the default 5-minute lifetime.
- **Prompt caching** (`enable_prompt_caching`): up to four cache points. The system blocks (the agent's prompt) and the last tool schema carry one each; the turn's `cache_volatile` system messages (memory facts, Files, notes) are rendered at the start of the turn's user message (`move_turn_notes_into_user_message`), not in `system`, so the system prefix stays the same from turn to turn; the message before the turn's user message (the end of the earlier turns) and the newest message carry the other two, each on its last block that is not thinking. Caching off renders every system message in `system` with no cache points.
- **Sampling**: `temperature` (default 0.2) goes only to models before the adaptive families (Opus 4.5, Sonnet 4.5, Haiku 4.5 and older) and only with thinking off; adaptive models reject it. The `anthropic` 1.x SDK has no typed sampling arguments, so it is sent in `extra_body`, decided in one helper (`_anthropic_sampling_body`). `top_p` / `top_k` are never sent. A unit test checks every registered Claude model's call arguments against the installed SDK's `messages.create` / `.stream` signatures. No request ends on an assistant turn (no prefill).
- **Refusal**: `stop_reason: refusal` is `StopReason.SAFETY_FILTER`; `stop_details` are logged and copied to `raw_provider_metadata`, and the turn's partial tool calls are dropped.

## Per-turn system text and the cached prefix

The turn's `cache_volatile` system messages (memory facts, the Files section, pending-action and hook notes) change from turn to turn. Every adapter that moves system text ahead of the messages renders them at the start of the turn's user message instead, with the person's own words after them in `<user_message>` (`move_turn_notes_into_user_message`; unmarked, a small model reads the two as one and answers the notes), so the text before the history is the agent's prompt alone and stays the same, and a provider's cache reaches into the history: Anthropic (with prompt caching on), the Responses adapters (OpenAI, xAI, Meta, DeepSeek; `instructions` is the prompt alone, with or without caching; OpenAI models from GPT-6.2 on do not cache `instructions`, so the same text goes to them as a leading developer message in `input`) and Gemini (`system_instruction`). The Chat Completions adapters (OpenAI, Moonshot, DeepSeek chat, local) send system messages where they stand, after the history, so the order is already stable.

## OpenAI reasoning effort

An OpenAI reasoning model (o-series, gpt-5, gpt-6) reasons on every call, and a call that names no effort gets the model's own default (`medium` on gpt-5.6 and gpt-6). So the Responses and Chat Completions adapters send the turn's `reasoning_effort` (default `medium`) on every call to one, with thinking on or off; thinking on adds `summary: auto` (Responses) for the reasoning summaries. The effort is clamped to the model (`openai_reasoning.py`): `max` on gpt-5.6 and gpt-6 Responses only, `none` (no reasoning) on gpt-5.1 and later and gpt-6-luna, and a model without `none` (gpt-6-astra, gpt-5, o-series) gets `low`. A model that does not reason (gpt-4o, gpt-4.1) gets no effort.

## Adapter I/O

Adapters stay `def complete` / `def stream`. Cloud providers use official async SDKs (`AsyncOpenAI`, `AsyncAnthropic`, Gemini `client.aio`) and await the Taskiq loop via `await_sdk`. Clients are cached per credentials on a command portal and reused only on the event loop that built them (a seat restored from a snapshot runs on a new loop and builds new ones; a snapshot drops the cache), at most `MOTET_SDK_CLIENT_CACHE_SIZE` (256) per SDK, least recently used dropped first; a tenant key's clients are dropped when its `provider:{p}` row changes (`vault.credential_changed`), so a rotated or removed key is never reused and two tenants never share a client.

Image `MediaPart`s are materialized at the renderer / adapter boundary. Motet stores the original artifact bytes. Before a provider request, `normalize_model_image_bytes` converts unsupported containers and fits either side to 4096px (`MODEL_VISION_MAX_SIDE`, DCI 4K width) so a full-page screenshot cannot exceed provider dimension limits (Anthropic rejects a side over 8000px).

Loop inference failures emit `agentic_loop_error` on the task stream, and `model_stream`'s own failure `model_error` (never a raw `error`, which a reader takes as the end of the turn). The orchestrator forwards each as an SSE `error` frame in the public error contract (`code` `turn_failed` unless the text names a more specific cause; the failure text is logged, not sent), then the `end` with `stop_reason=error` and empty `content`, so Chat Explorer paints an error notice on the live bubble rather than a reply ([agent-turn.md](./agent-turn.md)).

## Paths

- Types: `motet/core/types`, `motet/core/models`
- Adapters: `motet/core/models/adapters/providers/`
- Async SDK bridge: `motet/core/models/adapters/async_sdk.py`
- Provider keys: `motet/core/models/provider_keys.py` (resolver), `motet/core/models/provider_policy.py`
- Provider errors: `motet/core/models/adapters/provider_errors.py`
- Renderers: `motet/core/models/rendering/`
- Facade: `motet/interfaces/api/openai_compat/` (`MOTET_OPENAI_COMPAT_ENABLED`, default off)
