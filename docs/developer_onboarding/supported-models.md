# Supported models

This is the catalog a buyer and an operator both need: which providers Motet speaks natively, which model ids you can select today, and what “supported” actually includes. Switching provider is a credential and a registry key. Orchestration stays on one request and stream shape; adapters absorb the vendor wire.

The live list is the model registry. This page names providers and flagship ids so you can decide whether the stack fits. Aliases, dated snapshots, and newly registered models show up on `GET /api/v1/models` as soon as they land.

## What “supported” means

A model is supported when all of the following are true:

- It has a **ModelSpec** — capabilities, token limits, adapter routing, and (for cloud chat and reasoning models) shipped pricing for metering.
- A **provider adapter** translates Motet’s canonical protocol to that vendor’s API.
- **Contract tests** cover every spec: capabilities and the canonical request/response/stream shape.

That is more than “we can POST to the vendor.” Chat models get streaming and tools. Thinking is replayed across tool rounds where the vendor has a thinking protocol. Vision is declared per spec. Several providers expose a native web-search builtin. Prompt-cache prefixes stay stable across turns. OpenAI Responses calls send `store=false` (no server-side retention). Reasoning effort is a single ladder (`low` through `max`); adapters map it onto whatever rungs that model accepts, so a request does not fail because you asked for a rung the vendor does not name.

## Providers

Seven hosted APIs, any model endpoint you configure, and a mock for tests:

| Provider | Registry id | Credential | Notes |
|---|---|---|---|
| OpenAI | `openai` | `MOTET_OPENAI_API_KEY` | Responses by default; Chat Completions fallback on many chat models. Image-generation models are registered separately. |
| Anthropic | `anthropic` | `MOTET_ANTHROPIC_API_KEY` | Messages API. Account availability varies; some ids are date-stamped. |
| Google Gemini | `gemini` | `MOTET_GEMINI_API_KEY` | Native `generateContent`. Preview ids change when Google promotes a model. |
| xAI | `xai` | `MOTET_XAI_API_KEY` | Grok via Responses. |
| Meta | `meta` | `MOTET_META_API_KEY` | Muse Spark via Responses. |
| DeepSeek | `deepseek` | `MOTET_DEEPSEEK_API_KEY` | V4 Responses by default; Chat Completions fallback. |
| Moonshot | `moonshot` | `MOTET_MOONSHOT_API_KEY` | Kimi via Chat Completions. |
| Mock | `mock` | none | `mock-small` for tests and UI contracts. |

Stack default is `anthropic` / `claude-haiku-5-5`. See [Quick Start](./quick-start-guide.md#model-api-key) for the local key, and [Configuration Reference](./configuration-reference.md#model-configuration) for the full env set.

## Flagship models

Ids below are **registry keys** — the `name` you pass as `model_name`, and the second half of `provider/registry_key` on the OpenAI-compatible `/v1` facade. Previous-generation and dated ids stay registered; they are omitted here on purpose.

| Provider | Flagship registry keys | What they are good for |
|---|---|---|
| OpenAI | `gpt-6.3-astra`, `gpt-6.2-sol`, `gpt-6.1-terra`, `gpt-6-luna` | Flagship, balanced, mid-cost and low-cost. Tools, vision, and `openai.web_search` on the chat models. |
| Anthropic | `claude-fable-5-2`, `claude-opus-5-6`, `claude-sonnet-5-6`, `claude-haiku-5-5` | Long-horizon, flagship, balanced, and fast. Tools, vision, thinking, and `anthropic.web_search`. Fable 5.2, Opus 5.6 and Sonnet 5.6 always think; to make them think less, lower `reasoning_effort`. |
| Gemini | `gemini-4-carbon`, `gemini-4-neon`, `gemini-helium`, `gemini-4-hydrogen`, `gemini-3.8-flash`, `gemini-3.5-flash-lite` | Gemini 4 and 3.x. Tools and vision; thought signatures on Gemini 3+ tool rounds. |
| xAI | `grok-4.7`, `grok-4.6`, `grok-4.5` | Grok with tools, vision, thinking, and `xai.web_search`. |
| Meta | `muse-spark-1.3`, `muse-spark-1.2`, `muse-spark-1.1` | Muse Spark with tools, vision, thinking, and `meta.web_search`. |
| DeepSeek | `deepseek-v4.1-flash`, `deepseek-flash`, `deepseek-v4-pro`, `deepseek-v4-flash` | Pinned V4.1 Flash (`deepseek-v4.1-flash`; wire id `deepseek-flash`) with tools, vision, and `deepseek.web_search`. `deepseek-flash` is the floating current-Flash alias. The V4 ids (`deepseek-v4-pro`, `deepseek-v4-flash`) are also served. |
| Moonshot | `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `kimi-k3`, `kimi-k2.7-code`, `kimi-k2.7-code-highspeed`, `kimi-k2.6` | Kimi K3.1 Pro (+ highspeed) and K3 (vision, always-on thinking via `reasoning_effort`), K2.7 Code (+ highspeed; always-on thinking), and K2.6 (vision, toggleable thinking). Formula `moonshot.web_search` is not registered while Moonshot updates it — use `core.web_search` or MCP. |

Also registered, not listed above: GPT-6 Astra, the GPT-5.6 family (`gpt-5.6` is Sol), GPT-5.x minors, GPT-4o and GPT-4.1, Claude Fable 5.1 / 5, Opus 5.5 / 5, Sonnet 5.5 / 5 and the 4.x snapshots, Gemini 3.6 Flash, 3.1 Pro (Preview), 3 Flash (Preview), 3.1 Flash-Lite and 2.5 Flash-Lite, and the OpenAI image models `gpt-image-2.6-sunburst` (the default for `core.image_generation`), `gpt-image-2.6-flare` and `gpt-image-2`, which generate images and are not used for the agent chat loop.

Gemini and Kimi have no provider-native search builtin in the registry. Use [Motet’s `core.web_search`](./tool-ecosystem.md) or an MCP server.

## Your own models and gateways

Motet runs no chat model itself. Run one with Ollama, llama.cpp's server, vLLM or LM Studio, or put a gateway such as LiteLLM in front of several, and add it as a **model endpoint**: its address, what it signs in with and its models. The endpoint's name is the provider name its models are picked by. [Model endpoints](./model-endpoints.md) says how.

## How to see the live catalog

```bash
curl -H "Authorization: Bearer $MOTET_JWT_TOKEN" -s $MOTET_API_URL/api/v1/models
motet models
motet models --provider anthropic
```

```python
motet.models.list()
motet.models.list(provider="anthropic")
motet.models.get("anthropic", "claude-opus-5-5")
```

Each row includes `provider`, `name` (the registry key), `display_name`, `capabilities`, adapters, any native builtin tools, `requires_api_key`, `has_api_key`, `key_source` and `available`. `key_source` says whose key a call would use for the signed-in organization: `tenant` (the organization's own key), `platform` (the platform's key, when the organization's provider policy allows it) or `null` (no key); `has_api_key` is true when there is one. Neither includes the secret. `available` is false when a call could not be served: the model needs a key and has none. Chat Explorer’s composer model selector (`provider : model`) shows a key icon for keyed providers and lists only the models that are available. The Models page in Manage reads the same endpoint.

On the OpenAI-compatible facade, model ids are `provider/registry_key` — for example `anthropic/claude-opus-5-5`. See [The OpenAI-compatible endpoint](./openai-compatible-endpoint.md).

## How to pick a model

Stack default:

```bash
MOTET_MODEL_PROVIDER=anthropic
MOTET_MODEL_NAME=claude-opus-5-5
MOTET_ANTHROPIC_API_KEY=...
```

An agent config can set `model_provider` and `model_name` per agent. Chat Explorer and `motet chat` take `--provider` / `--model-name` as a per-turn override. From a command:

```python
motet.models.infer("anthropic", "claude-opus-5-5", messages=[...])
```

Routing order is request override, then the tenant **ModelProfile**, then the ModelSpec defaults, then the provider default. The protocol behind that is [Canonical LLM Protocol](./canonical-llm-protocol.md).

## Where it stops

- **Registered is not the same as callable on your key.** Vendor accounts differ — especially Anthropic — and preview ids can disappear when a vendor promotes a model.
- **This page is not the full registry.** Use `GET /api/v1/models` when you need every alias and dated snapshot.
- **A model endpoint is as capable as you declare it.** Motet does not ask the server what a model can do, does not repair its output, and cannot set its context window.
- **Image models are image output**, not chat. They do not run the agent loop.
- **Pricing is in the spec, not copied here.** Rates change; metering reads the registry. Image models are registered without a price, so they do not contribute `cost_usd`.
- **A live canary against the vendor is opt-in** (`MOTET_LIVE_ADAPTER_MATRIX`). Contract tests run in CI; they do not spend against your keys.
- **New models appear when a ModelSpec is registered** and an adapter can serve them. Until `GET /api/v1/models` lists the id, the stack does not have it.

## Where to go next

- [Canonical LLM Protocol](./canonical-llm-protocol.md): the request and stream shape adapters translate
- [Configuration Reference](./configuration-reference.md#model-configuration): keys, defaults, thinking, live-matrix flags
- [Spend and budgets](./spend-and-budgets.md): what those calls cost, and the limits an admin sets
- [Streaming responses](./streaming-responses.md): the events a turn sends as it runs
- [Local Development Setup](./local-development-setup.md): putting a key in the compose stack
